"""On-demand history from existing RRD, controller journal and shared snapshot."""
import json
import math
import re
import socket
import subprocess
import threading
import time
from r1_collection import read_snapshot
from r1_thermal import attach


def read_window(start, end, cached=()):
    def number(x,hi):
        try: n=float(x)
        except (TypeError,ValueError): return None
        return n if math.isfinite(n) and 0<=n<=hi else None
    perl="""use RRDs; use JSON::PP;
    my ($from,$until,$node)=@ARGV;
    my @args=('-s',$from-60,'-e',$until-1,'-r',60);
    push @args,'--daemon','unix:/var/run/rrdcached.sock' if -S '/var/run/rrdcached.sock';
    my $file='/var/lib/rrdcached/db/pve-node-9.0/'.$node;
    my ($first,$step,$names,$data)=RRDs::fetch($file,'AVERAGE',@args);
    die RRDs::error if RRDs::error;
    # At the archive boundary, drop only the expired prefix. Never upsample.
    for my $skip (0,60,120) {
        last if $step==60 || $from+$skip >= $until;
        $args[1]=$from+$skip;
        ($first,$step,$names,$data)=RRDs::fetch($file,'AVERAGE',@args);
        die RRDs::error if RRDs::error;
    }
    die 'unexpected resolution' unless $step==60;
    my ($cpu)=grep {$names->[$_] eq 'cpu'} 0..$#$names;
    die 'missing cpu' unless defined $cpu;
    print encode_json([map {[$first+$_*$step,$data->[$_][$cpu]]} 0..$#$data]);"""
    usage={t:round(v*100,1) for t,v in json.loads(subprocess.check_output(['perl','-e',perl,str(start),str(end),socket.gethostname().split('.')[0]],timeout=12)) if number(v,1)!=None}
    buckets=[[[] for _ in range(7)] for _ in range((end-start)//60)]
    journal=subprocess.check_output(['journalctl','-u','r1-fan-curve','-q','--no-pager','-o','short-unix','--since',f'@{start}','--until',f'@{end}'],text=True,timeout=30)
    pattern=re.compile(r'^(\d+)\.\d+ .*?: cpu=(\S+) drive=(\S+) fans=(\S+)/(\S+) .*? applied=\((\d+), (\d+)\)$')
    for line in journal.splitlines():
        match=pattern.match(line)
        if not match:continue
        t,c,d,f2,f3,p2,p3=match.groups()
        idx=(int(t)-start)//60
        if not 0<=idx<len(buckets):continue
        for k,(v,limit) in enumerate(zip((c,d,None,f3,f2,p3,p2),(105,80,1,20000,20000,255,255))):
            n=number(v,limit)
            if n is not None:buckets[idx][k].append(n*100/255 if k>=5 else n)
    rows=[]
    for i,cols in enumerate(buckets):
        t=start+i*60
        if t in usage:cols[2].append(usage[t])
        rows.append(dict(t=t,n=[len(a) for a in cols],avg=[round(sum(a)/len(a),1) if a else None for a in cols],peak=[round(max(a),1) if a else None for a in cols]))
    # Seed only exact timestamps in the overlap. Fresh journal entries win.
    for old in cached:
        if start <= old['t'] < end and 'thermal' in old:
            rows[(old['t']-start)//60]['thermal'] = old['thermal']
    attach(rows, start, end)
    snap=read_snapshot()
    current=None
    if snap['freshness']['valid']:
        f=snap['fans'] or {}
        current=dict(at=int(time.time()-snap['freshness']['age_seconds']),cpu=snap['cpu'],usage=snap['cpu_usage'],
                     nvme=round(snap['storage'][0][1],1) if snap['storage'] and snap['storage'][0][1]!=None else None,
                     rpm=[f.get('fan3_input'),f.get('fan2_input')],pwm=[round(f[k]*100/255,1) if f.get(k)!=None else None for k in ('pwm3','pwm2')])
    return rows, current


class History:
    def __init__(self, path, save, reader=None):
        self.path, self.save, self.reader = path, save, reader
        self.lock = threading.Lock()
        self.data = None
        self.retry = 0
        self.failed = False

    @staticmethod
    def validate(rows, end):
        if len(rows) != 1440 or end % 60:
            raise ValueError("invalid history")
        for i, row in enumerate(rows):
            if row['t'] != end-(1440-i)*60 or any(len(row[k]) != 7 for k in ('avg','peak','n')):
                raise ValueError("invalid minute")
            if 'thermal' in row:
                v = row['thermal']
                if (not isinstance(v, dict) or set(v) != {'count', 'ms'}
                        or any(type(x) is not int or not 0 <= x < 10**20 for x in v.values())):
                    raise ValueError('invalid thermal delta')
            for n,a,b in zip(row['n'],row['avg'],row['peak']):
                if not isinstance(n,int) or n < 0 or (n == 0 and (a is not None or b is not None)) or (
                    n and not (0 <= a <= b and math.isfinite(b))):
                    raise ValueError("invalid sample")

    def get(self, after, now=None):
        now = int(time.time()) if now is None else now
        # Collector samples through second 8. Allow journal delivery before publishing.
        end = (now-10)//60*60
        if not self.lock.acquire(timeout=1):
            return None
        try:
            if self.data is None and not self.retry:
                try:
                    saved = json.loads(self.path.read_text())
                    self.validate(saved['rows'], saved['end'])
                    if saved['end'] <= end:
                        self.data = saved
                except (OSError,ValueError,KeyError,TypeError):
                    pass
            prev = self.data
            if (not prev or end > prev['end']) and now >= self.retry:
                try:
                    start = max(end-86400, prev['end']-120) if prev else end-86400
                    if self.reader is None:
                        cached = prev['rows'][-2:] if prev else ()
                        delta, snapshot = read_window(start, end, cached)
                    else:
                        delta, snapshot = self.reader(start, end)
                    rows = ([r for r in prev['rows'] if r['t'] < start] if prev else []) + delta
                    rows = rows[-1440:]
                    self.validate(rows,end)
                    latest = dict(rows=rows, current=snapshot, end=end, exported=now)
                    self.save(self.path,latest)
                    self.data = latest
                    self.failed = False
                except Exception:
                    self.failed = True
                    self.retry = now+30
            d = self.data
            if not d:
                return None
            rows = d['rows']
            if after == d['end']:
                rows = []
            elif rows[0]['t'] <= after < d['end']:
                rows = [r for r in rows if r['t'] >= after-120]
            return dict(d,rows=rows,error=self.failed or d['end'] > end)
        finally:
            self.lock.release()
