# 在 Linux 上常驻观微

选择一台持续开机、能访问监测目标和告警渠道的 Linux 主机，使用 systemd 管理进程。下文假设项目源码已放在 `/opt/weiguan`，主机有 Python 3.11 或以上版本及 venv，并且已有专用用户和用户组 `guanwei`。

## 安装和配置

在主机上执行以下首次安装步骤。可编辑安装使项目使用 `/opt/weiguan/.cache` 保存 SQLite 数据。项目源码、虚拟环境和配置由部署管理员维护。只向服务账户授予读取所选日志及遍历其父目录的权限，并在启动前创建缓存目录。

```bash
cd /opt/weiguan
sudo python3 -m venv .venv
sudo .venv/bin/python -m pip install -e .
sudo install -d -o guanwei -g guanwei -m 0700 .cache
sudo install -o root -g guanwei -m 0640 examples/monitor.json monitor.json
sudoedit /opt/weiguan/monitor.json
```

在 `/opt/weiguan/monitor.json` 中，将[示例配置](monitor.json)里的目标改为实际健康检查地址。示例选择飞书渠道。需要本机演练时，使用 `"notification_channel": "log"`，可用下方的 `journalctl` 查看通知。

首次创建凭证文件时执行 `sudo install -m 0600 /dev/null /opt/weiguan/monitor.env`，已有文件直接用 `sudoedit /opt/weiguan/monitor.env` 编辑。启用飞书推送时在其中设置 `GUANWEI_FEISHU_WEBHOOK_URL`。机器人启用签名校验时同时设置 `GUANWEI_FEISHU_SIGNING_SECRET`，并保持主机时间同步。团队使用时将 `monitor_url` 设为登录网关的监控页，并按[团队权限配置](../README.md#权限和安全配置)设置网关和服务。启用模型诊断时，将 `live_diagnosis` 改为 `true`，在同一环境文件中设置 `OPENAI_API_KEY` 和 `OPENAI_MODEL`。

## 服务级隔离

隔离由 Linux 上的 systemd 系统服务实施，Windows 本地直接启动应用时不会加载该单元。监测、诊断和通知共享同一进程权限，单个任务之间没有独立沙箱。服务以专用账户 `guanwei` 运行，清空 Linux capabilities，并阻止通过执行其他程序获取更高权限。

`ProtectSystem=strict` 将代码、配置、目标日志等常规文件系统设为只读，项目内仅为 `/opt/weiguan/.cache` 显式开放写入。服务拥有私有的可写临时目录。宿主机其他进程在 `/tmp` 或 `/var/tmp` 生成的日志应迁到稳定的日志目录，再更新监测配置。单元保留网络访问，供健康检查、模型调用和飞书推送使用。[systemd 执行环境说明](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)

## 启动、重启和查看日志

```bash
sudo install -m 0644 /opt/weiguan/examples/guanwei-monitor.service /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/guanwei-monitor.service
sudo systemctl daemon-reload
sudo systemctl enable --now guanwei-monitor.service
systemctl status guanwei-monitor.service
sudo journalctl -u guanwei-monitor.service -b -n 50 --no-pager
sudo journalctl -fu guanwei-monitor.service
```

服务在后台监听 `127.0.0.1:8000`，启动一个 Uvicorn 进程。内部诊断线程数由 `AGENT_WORKER_COUNT` 控制，多个服务器进程会同时启动监测循环。调整监测目标、环境变量或线程数后，执行 `sudo systemctl restart guanwei-monitor.service`。更换服务单元后先执行 `sudo systemctl daemon-reload`。

启动后可核对已加载的身份和隔离设置，再查看服务进程实际看到的挂载选项。项目目录应显示 `ro`，缓存目录应显示 `rw`。

```bash
systemctl show guanwei-monitor.service -p User -p NoNewPrivileges -p CapabilityBoundingSet -p ProtectSystem -p ReadWritePaths -p PrivateTmp
pid=$(systemctl show guanwei-monitor.service -p MainPID --value)
sudo nsenter --target "$pid" --mount -- findmnt --target /opt/weiguan --output TARGET,OPTIONS
sudo nsenter --target "$pid" --mount -- findmnt --target /opt/weiguan/.cache --output TARGET,OPTIONS
```

主机启动时 systemd 会拉起观微，进程异常退出后会在 5 秒后尝试重启。主机关机、睡眠或断网期间，本机无法持续探测和推送。如需发现监测主机自身宕机，应在另一台主机上独立探测它。
