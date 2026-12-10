"""Internal display defaults and fast-group contract; public projection stays separate."""
import time
from r1_site_config import SITE

FAST_FIELDS = ('cpu', 'cpu_usage', 'storage',
               'bay_states', 'mem_total', 'mem_used', 'uptime', 'fans')

def empty_display():
    return {'cpu': None, 'cpu_usage': None,
            'storage': [], 'bay_states': [],
            'storage_usage': [None] * 5, 'storage_capacity': [None] * 5,
            'mem_total': None, 'mem_used': None, 'uptime': None, 'ip': '--',
            'vms': [(f'VM {v}', 'UNKNOWN') for v in SITE.vmids],
            'fans': None, 'control': {}, 'rgb': None,
            'clock': time.strftime('%H:%M'), 'captured_at': 0}
