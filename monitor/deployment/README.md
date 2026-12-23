# A100 与 nss-d 的 Grafana 对接

本目录整理自 2026-12-23 的 `monitor-20261223` 发布，用于已有 `fastkv-20261220` 双机环境。只在云端安装。调度前端沿用同源主机的 3001 端口和 `var-device`，原 `ad9hqhg` 面板与 Docker 配置保持原样。无需改动推理引擎或 WebUI。

## 依赖及边界

- 使用正式部署用户的 Linux systemd 用户管理器、Python 3.10+、Grafana 12.4.18 和现有 Prometheus。无需 root。双机采集目标应已配好。云端 node/GPU 为 19100/19400，边端为 9100/9400。保留现有网络限制。
- 部署根目录需要 `splitwise_cloud/monitor/grafana/dashboards/ad9hqhg.json`、`config/services.json`、`bin/gpu-metrics.py` 和 `envs/monitor/bin/python`。后者须可通过 `nvidia-ml-py` 提供的 `pynvml` 读取 GPU 0。保留现有 `dual-a100-prometheus` 和 `dual-a100-gpu-metrics` 用户服务。
- 采集器属于基础部署包，Git 不含该现场文件。`integrate.py` 要求其 SHA-256 与 `SOURCE_SHA256` 相符，校验启动参数，生成仅增加温度指标的副本。若基础包不同，先审查代码和标签，再适配及验证。不要跳过校验。
- Grafana 只绑定回环 13001，以只读 Viewer 提供匿名访问。云端代理在指定 VLAN 地址的 3001 端口仅接受一台获准工作站，允许调度页 18010 嵌入。云端本机用户也可访问回环接口。仅适用于受控网络，不应向公网开放。勿同时启动占用 3001 的 Docker 实例。
- 仓库版将地址移至本地 `site.json`，仅在停机时安装。与最初在线接入脚本相比，安装时用 `--once` 验证 NVML，实际 HTTP 采集验证移到启动后。脚本仅执行用户级 daemon-reload，不启动或重启服务。

## 安装

先按正式操作流程释放模型并停机，备份现有监控发布目录、用户单元和 drop-in。以下为**新装**示例。在云端设置 `BASE` 为部署根目录绝对路径，`SRC` 为本仓库的绝对路径，`DEB` 为已通过 Grafana 官方签名 APT 索引核对的 Linux amd64 安装包路径。使用无空格的路径。新建独立发布目录，勿覆盖已有版本。

```bash
set -eu
umask 077
G="$BASE/releases/monitor-20261223"
mkdir "$G"
cp "$SRC"/monitor/deployment/{access,settings,configure,dashboards,integrate}.py "$G/"
cp "$SRC/monitor/deployment/site.example.json" "$G/site.json"
cd "$G"
printf '%s  %s\n' 4e84cb9ffa1e012596d04630f7e33a0805c2ccde0ad3dcc91be347cb2f39908f "$DEB" | sha256sum -c -
dpkg-deb -x "$DEB" dist
```

将示例中的三个文档地址分别替换为 cloud、edge 和 workstation 的实际私网 IPv4。工作站应填写代理看到的源地址。确认与调度设备记录、采集器绑定和 Prometheus 目标一致。随后在该目录依次执行：

```bash
python3 -B configure.py
python3 -B integrate.py
```

前者生成本地密钥、配置、数据源、面板副本及两个用户单元。后者检查 GPU 利用率、显存已用量、剩余量和温度，并安装四个 drop-in。配置冲突时停止并核对旧版本，不要覆盖他人配置。安装过程失败时保持停机，检查已写入的文件并按下文回退。密钥、站点配置、数据库、日志、安装包和备份都留在部署目录。

## 启停与验收

1. 授权启动后，按两端 `releases/fastkv-20261220/ops.py` 的 `check` 和 `start` 流程先端后云启动。保留 GPU 占用保护。Prometheus 通过 Wants 拉起 Grafana 及访问代理。原 `health` 和 `release.py verify` 不覆盖新增单元。
2. 云端检查以下命令。两项 Grafana 服务应分别为 active，四个采集目标应分别为 up，GPU 0 应有四种实测指标。将 `CLOUD` 设置为站点云端地址。

```bash
systemctl --user is-active dual-a100-grafana
systemctl --user is-active dual-a100-grafana-access
curl -fsS http://127.0.0.1:13001/api/health
curl -fsS 'http://127.0.0.1:19091/api/v1/targets?state=active'
curl -fsS "http://$CLOUD:19400/metrics" | grep '^DCGM_FI_DEV_'
```

3. 从获准工作站访问调度页，打开硬件监控大盘并切换两台设备。等待至少一个完整的 1 分钟速率窗口，确认显存、CPU、内存、网络和 GPU 温度均有数据。网络图是网卡字节速率，不能用作 iperf3 可用带宽。共享主机读数包含其他任务。
4. 停机时先释放模型，确认没有请求和槽位占用，再按原 `ops.py stop` 先云后端执行。检查两个 Grafana 服务的 ActiveState 均为 inactive，二者通过 PartOf 跟随 Prometheus 停止。

## 回退及验证范围

停机后从 `~/.config/systemd/user/` 移出本次安装的 `dual-a100-grafana.service`、`dual-a100-grafana-access.service`，以及 `dual-a100-{gpu-metrics,prometheus,grafana,grafana-access}.service.d/` 下各自的 `wyy-monitor-20261223.conf`。仅处理本次安装的文件，恢复原备份，运行 `systemctl --user daemon-reload`。保留发布目录与数据。下次获准启动时复核原采集器和调度准入。无需回退模型版本。

2026-12-23 现场原版已核对四个采集目标、两台机器各五张图及停机状态。仓库整理版的离线测试覆盖配置生成、地址过滤、单元冲突、采集器校验和联动配置。重新部署后还需按上文验证真实服务。仓库根目录测试命令为：

```bash
python -B -m unittest tests.test_monitor_deployment tests.test_prometheus_metrics
```
