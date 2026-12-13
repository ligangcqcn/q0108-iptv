# Q0108 IPTV 源分发

本仓库只做一件事：**为机顶盒提供一个稳定的公网 M3U 地址**，解决"PC 不常开机、盒子无法自动更新直播源"的问题。

## 盒子订阅地址

```
https://cdn.jsdelivr.net/gh/ligangcqcn/q0108-iptv@main/sources/final.m3u
```

备用（jsDelivr 不通时换这个）：

```
https://raw.githubusercontent.com/ligangcqcn/q0108-iptv/main/sources/final.m3u
```

在 TVBox 影视仓的「直播源」里填入上面的地址即可，盒子每次启动自动拉最新。

## 维护方式

- **体检与清理在本地 PC 做**（国内 IP 才准）：`scripts\run_maintenance.ps1`
- 清理完成后推到本仓库，盒子下次启动自动生效
- Actions 每日仅做连通性观察并出报告，**不自动删源**（境外 IP 误判率高，详见 `.github/workflows/daily.yml` 注释）

## 内容边界（刻意不包含）

- 不含设备信息、内网 IP、日志、密钥
- 不含点播配置
- 只有 `sources/final.m3u`（频道列表）与通用体检脚本
