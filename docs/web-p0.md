# P0 Web 账号迁移与权限边界

从旧版直接升级时，同时完成 [P1 写入隔离](web-p1.md) 的单元安装和验证。原有采集器、温控、前屏及对应单元保持不变。Web 以独立无登录用户 r1-web 运行，不加入设备、日志或 PVE 管理组。Web 仍负责密码、会话、CSRF、来源验证和公开页面脱敏。

## 信任范围

- systemd 持有 /run/r1-web-control.sock，root:r1-web 0660。代理仅接收该 Unix 流套接字，核对 SO_PEERCRED，最多并行处理 8 个连接。请求上限 16 KiB，响应上限 4 MiB。超时不重放写操作。
- 代理以 root 运行，无额外 Linux capabilities，设备只放行 fb0 读。只返回固定字段、历史摘要或镜像。历史仍使用原 History 增量缓存。面板、RGB、风扇模式、曲线、主题、内存容量及 VM 选择均有独立校验。代理不接收文件名、命令行、日志过滤条件、原始 PWM 或寄存器写入。
- Web 进程若失陷，仍可能调用允许的管理操作，包括读取控制台镜像、修改安全范围内的曲线。代理校验进程身份，无法替代用户认证。代理故障时不降级到直接设备访问。独立温控不依赖代理。
- 代理首次请求时启动，正常每 15 秒的看板更新会使其持续运行。后续对比须合计两个服务的内存和 CPU。若启用 Web 指标，代理单独设置同名 R1_WEB_METRICS，镜像编码和曲线读取计数归代理。

## 全新安装准备

先核对目标主机和路径。仅在账号、程序目录和配置均不存在的新系统上执行以下示例。已有部署跳至迁移前提，避免覆盖账号、主题或站点配置。当前目录应为已审核的干净发行包，不要复制开发工作区或任何私有配置。

```sh
set -e
sha256sum -c SHA256SUMS.txt
useradd --system --user-group --no-create-home --shell /usr/sbin/nologin r1-web
install -d -m 0755 /opt/r1-panel/current /etc/r1-panel
install -d -m 0700 /var/lib/r1-web
install -d -o r1-web -g r1-web -m 0700 /var/lib/r1-web-private
cp -R . /opt/r1-panel/current/
cd /opt/r1-panel/current
python3 -m venv --without-pip .venv
install -o root -g r1-web -m 0640 /dev/null /etc/r1-panel/web-site.json
printf '%s\n' '{}' > /etc/r1-panel/web-site.json
printf '%s\n' '{"theme":"mocha"}' > /var/lib/r1-web/theme.json
runuser -u r1-web -- test -r /etc/r1-panel/web-site.json
runuser -u r1-web -- test -x .venv/bin/python
```

核对包内脚本和字体均可由专用账号读取。站点已设置标称内存时，将该值同步到 Web 专用配置。返回硬件程序目录后继续 README 的安装步骤。

## 迁移前提

1. 保留现有程序、四份现场主单元、权限和配置备份。对照现场生成完整候选主单元，禁止直接用示例覆盖。不要移动或放宽 /root 权限。Web 和代理使用独立受信任目录 /opt/r1-panel/current，含可执行的 Linux 虚拟环境、字体及完整程序。所有父目录、代码及依赖都不允许 Web 写入。
2. 原 /var/lib/r1-web 保持 root 私有，保留 theme.json、memory.json（如有）、vm-monitor.json、rgb-verified 与 history-v1.json。新装由管理员预置 Mocha 主题，绝不自动创建验证标记。新建独立 /var/lib/r1-web-private，属主 r1-web，0700。已有账号仅迁移必要的管理员摘要、仍有效的初始密码文件及适用的 TLS 文件，0600。不递归改旧目录属主，不输出秘密，不重新初始化账号。
3. 将经审核的 Web 环境配置放到 /etc/r1-panel/web.env，root 私有。保留现场监听、TLS、公开范围、来源和代理设置。环境文件不能覆盖 R1_SITE_CONFIG。代理使用真实站点配置，Web 使用 root 管理的 /etc/r1-panel/web-site.json，仅含同步的 nominal_memory_gib（未设置时用空对象），root:r1-web 0640。调整站点默认容量时同步两处。管理页保存的内存偏好优先于站点默认值，由代理写入，Web 进程无需访问共享目录。代理未指定站点时沿用可选默认文件，缺失时使用内建默认值。若原服务有显式站点，须为代理提供等价的受保护配置，显式路径缺失仍应报错。Web 屏蔽 /run/rrdcached.sock、/var/lib/rrdcached 和 /var/lib/r1-panel。确认风扇及共享状态目录存在。旧密码摘要和环境文件只保留于受保护的回退材料中，避免代理访问不需要的秘密。
4. 在隔离 Linux 上先验证单元、依赖和设备权限。用模拟后端检查未授权 UID、root 启动拒绝、失联、曲线回执与回退、匿名脱敏、认证及镜像一致性。确认 Web 无法打开原始快照、前屏控制套接字、日志、设备、PVE 配置或写入共享配置。确认代理可读 fb0、历史、快照及前屏状态，不能写屏。核对字体、色彩、标称内存、历史增量及原频率。未完成前不替换线上 Web。
5. 经批准仅切换 Web 及配套 socket 和代理，检查另外三个服务的实例未变。若失败，停止候选 Web、socket 和代理，恢复原 Web 主单元和配置，重载并只启动原 Web。切换期间若修改过密码，先核对新旧凭据状态，避免回退恢复旧密码。保留候选材料。
