# 电信 + 移动双 PPPoE 多出口（mwan3）配置与使用

适用固件：本仓库构建的 Cyber3588-AIB iStoreOS（已含 mwan3 / luci-app-mwan3 /
ppp / ppp-mod-pppoe / ip-full，策略路由内核内建）。

三个网口分工（接口与网卡的对应关系已在设备上确认）：

| 接口 | 网卡 | 用途 |
|---|---|---|
| `eth0` | Intel I226（驱动 `igc`） | `wan`（pppoe-wan），第一条 PPPoE |
| `eth1` | RTL8125B（驱动 `r8169`） | `wan2`（pppoe-wan2），第二条 PPPoE |
| `eth2` | RTL8125B（驱动 `r8169`） | `lan`，192.168.199.1/24 |

> 本文按 `wan` = 电信、`wan2` = 移动书写。
> eth 编号与外壳丝印的对应关系未确认，先按第 0 步用插拔网线确认。
> 用户设备上第二个 WAN 的名称是 `WAN2`，不是 LuCI 固定默认名；设备上已有 `WAN2` 时不要再新建 `wan2`，把下文所有 `wan2` 换成 `WAN2`（大小写敏感）。
> 表中的用途来自当前设备配置，不是本固件强制写入的出厂拓扑。全新刷写后必须先检查 LAN 桥端口。

---

## 0. 确认物理网口对应关系

SSH 登录路由器（root@192.168.199.1）后：

```sh
ip -br link
```

只插一根网线到某个口，看哪个 eth 出现 `LOWER_UP`（或 `cat /sys/class/net/eth*/carrier`
输出 1）。依次确认电信、移动、LAN 三口对应的 eth 名。下文按
电信=eth0、移动=eth1、LAN=eth2 书写，若实际不同请替换。

检查现有 LAN 设备及桥端口（不输出宽带账号密码）：

```sh
uci -q get network.lan.device
uci show network | grep -E '\.(name|ports|device)='
ip link show master br-lan
```

本仓库只设置全新刷写的 LAN 地址，不改变官方网口映射。若 `br-lan` 仍包含 `eth1`，不能直接把它用于第二条 PPPoE。先备份配置，在 LuCI「网络 → 设备」把 LAN 桥端口调整为仅已确认的 `eth2`，应用后可能断开管理连接；把管理电脑接到该口并重新登录，确认桥端口后再继续。不要把尚未确认的管理口直接移出桥。

## 1. 网络接口（PPPoE 拨号）

把下面整段复制执行，**先替换两个账号密码**：

```sh
(
# 不满足拓扑前提时只退出本段，不修改拨号配置。
lan_bridge=$(uci show network | sed -n "s/^network\.\([^.=]*\)\.name='br-lan'$/\1/p")
set -- $lan_bridge
[ "$#" -eq 1 ] && [ "$(uci -q get network.lan.device)" = br-lan ] &&
  [ "$(uci -q get "network.$1.ports")" = eth2 ] || {
  printf '%s\n' '先确认 br-lan 仅使用 eth2，再配置第二条 PPPoE。' >&2
  exit 1
}

# 电信（默认 wan 已存在，明确设备 eth0，改为 PPPoE）
uci set network.wan.device='eth0'
uci set network.wan.proto='pppoe'
uci set network.wan.username='电信宽带账号'
uci set network.wan.password='电信宽带密码'
uci set network.wan.mtu='1492'
uci set network.wan.metric='10'
uci set network.wan.ipv6='auto'

# 移动（新建 wan2，设备 eth1）
uci set network.wan2=interface
uci set network.wan2.device='eth1'
uci set network.wan2.proto='pppoe'
uci set network.wan2.username='移动宽带账号'
uci set network.wan2.password='移动宽带密码'
uci set network.wan2.mtu='1492'
uci set network.wan2.metric='20'
uci set network.wan2.ipv6='auto'

uci commit network
)
```

说明：
- `metric 10/20`：mwan3 停用时的兜底顺序（电信优先），不影响 mwan3 工作时的分流。
- `mtu 1492`：PPPoE 标准值；MSS 钳制由防火墙 wan zone 的 mtu_fix 完成（默认开）。
- `99-lan-ip` 只设置地址，不调整桥端口；仅当第 0 步确认 LAN 已使用 `eth2` 时才无需改动。保留配置升级沿用设备现有地址。

## 2. 防火墙：wan2 加入 wan zone

```sh
(
# 按名称找到唯一的 wan zone，不依赖 zone 排列顺序。
wan_zone=$(uci show firewall | sed -n "s/^firewall\.\([^.=]*\)\.name='wan'$/\1/p")
set -- $wan_zone
[ "$#" -eq 1 ] || { printf '%s\n' '未找到唯一的 wan zone，请检查防火墙。' >&2; exit 1; }
uci -q del_list "firewall.$1.network=wan2" || true
uci add_list "firewall.$1.network=wan2" && uci commit firewall || exit 1

# 输出实际 network 列表，应同时包含 wan 和 wan2。
uci get "firewall.$1.network"
)
```

两个 WAN 共用 wan zone 的 masquerade 与 mtu_fix，LAN→任一 WAN 可转发。

## 3. mwan3 完整配置

整段复制执行：

```sh
# ---- 清空自带默认配置 ----
# mwan3 安装后自带一份 /etc/config/mwan3（wan/wan6/wanb 及示例成员、策略、规则）。
# 下面的配置是在已有 section 上覆盖，默认的 track_ip、use_member 列表会被保留，
# 所以先删掉全部 section 再重建。
while :; do
  s=$(uci show mwan3 | sed -n 's/^mwan3\.\([^.=]*\)=.*/\1/p' | head -n 1)
  [ -n "$s" ] || break
  uci -q delete "mwan3.$s" || exit 1
done

uci set mwan3.globals=globals
uci set mwan3.globals.mmx_mask='0x3F00'
uci set mwan3.globals.local_source='lan'

# ---- 接口健康检查 ----
uci set mwan3.wan=interface
uci set mwan3.wan.enabled='1'
uci set mwan3.wan.family='ipv4'
uci set mwan3.wan.track_method='ping'
uci set mwan3.wan.reliability='1'
uci set mwan3.wan.count='1'
uci set mwan3.wan.timeout='2'
uci set mwan3.wan.interval='5'
uci set mwan3.wan.down='3'
uci set mwan3.wan.up='3'
uci add_list mwan3.wan.track_ip='223.5.5.5'
uci add_list mwan3.wan.track_ip='119.29.29.29'

uci set mwan3.wan2=interface
uci set mwan3.wan2.enabled='1'
uci set mwan3.wan2.family='ipv4'
uci set mwan3.wan2.track_method='ping'
uci set mwan3.wan2.reliability='1'
uci set mwan3.wan2.count='1'
uci set mwan3.wan2.timeout='2'
uci set mwan3.wan2.interval='5'
uci set mwan3.wan2.down='3'
uci set mwan3.wan2.up='3'
uci add_list mwan3.wan2.track_ip='114.114.114.114'
uci add_list mwan3.wan2.track_ip='223.6.6.6'

# ---- 成员（metric 决定主备，weight 决定同 metric 下的负载比例）----
uci set mwan3.wan_m1_w1=member
uci set mwan3.wan_m1_w1.interface='wan'
uci set mwan3.wan_m1_w1.metric='1'
uci set mwan3.wan_m1_w1.weight='1'

uci set mwan3.wan2_m1_w1=member
uci set mwan3.wan2_m1_w1.interface='wan2'
uci set mwan3.wan2_m1_w1.metric='1'
uci set mwan3.wan2_m1_w1.weight='1'

uci set mwan3.wan_m2_w1=member
uci set mwan3.wan_m2_w1.interface='wan'
uci set mwan3.wan_m2_w1.metric='2'
uci set mwan3.wan_m2_w1.weight='1'

uci set mwan3.wan2_m2_w1=member
uci set mwan3.wan2_m2_w1.interface='wan2'
uci set mwan3.wan2_m2_w1.metric='2'
uci set mwan3.wan2_m2_w1.weight='1'

# ---- 策略 ----
# 负载均衡：两条同 metric，按 weight 1:1 分担；任一离线自动全切另一条
uci set mwan3.balanced=policy
uci add_list mwan3.balanced.use_member='wan_m1_w1'
uci add_list mwan3.balanced.use_member='wan2_m1_w1'
uci set mwan3.balanced.last_resort='default'

# 主备：电信主、移动备（电信恢复自动切回）
uci set mwan3.failover=policy
uci add_list mwan3.failover.use_member='wan_m1_w1'
uci add_list mwan3.failover.use_member='wan2_m2_w1'
uci set mwan3.failover.last_resort='default'

# 单出口策略（按目的分流时引用）
uci set mwan3.telecom_only=policy
uci add_list mwan3.telecom_only.use_member='wan_m1_w1'
uci set mwan3.telecom_only.last_resort='unreachable'

uci set mwan3.mobile_only=policy
uci add_list mwan3.mobile_only.use_member='wan2_m1_w1'
uci set mwan3.mobile_only.last_resort='unreachable'

# ---- 规则 ----
# 默认走负载均衡；sticky 缓存匹配连接的出口，减少出口跳变。
# 不保证同一设备的所有连接固定出口；固定出口应使用单出口策略。
uci set mwan3.default_rule=rule
uci set mwan3.default_rule.dest_ip='0.0.0.0/0'
uci set mwan3.default_rule.use_policy='balanced'
uci set mwan3.default_rule.sticky='1'
uci set mwan3.default_rule.sticky_timeout='600'

uci commit mwan3
```

## 4. DNS（统一使用公共 DNS）

```sh
uci -q delete dhcp.@dnsmasq[0].server
uci add_list dhcp.@dnsmasq[0].server='223.5.5.5'
uci add_list dhcp.@dnsmasq[0].server='119.29.29.29'
uci set dhcp.@dnsmasq[0].noresolv='1'
uci commit dhcp
```

`noresolv=1` 让 dnsmasq 忽略 PPPoE 下发的运营商 DNS，统一用公共 DNS；它不约束 DNS 请求走哪条出口，也不保证 CDN 解析结果与业务出口匹配。需要按线路解析时，应另行配置并在设备上验证 DNS 路由策略。

## 5. 生效与开机自启

```sh
/etc/init.d/network restart
/etc/init.d/firewall restart
/etc/init.d/dnsmasq restart
/etc/init.d/mwan3 enable
/etc/init.d/mwan3 restart
```

## 6. 验证

```sh
# 拨号是否成功（看 "up": true 与 ipv4-address）
ifstatus wan
ifstatus wan2

# mwan3 总览：两接口应 online，policy balanced 下两成员 active
mwan3 status
mwan3 interfaces
mwan3 policies

# 策略路由（mwan3 为每个 WAN 建独立路由表，表号在运行时分配，不要假定是 1、2）
ip rule show
ip route show table all | grep pppoe

# 两条线路各自的出口 IP（被运营商 NAT 时显示的是内网地址）
ifstatus wan | grep -A2 ipv4-address
ifstatus wan2 | grep -A2 ipv4-address
```

分担与出口验证要从 **LAN 设备** 做起；路由器自身流量受 `local_source`、策略路由和应用绑定影响，不能代替 LAN 侧验证。
默认规则开了 sticky，缓存匹配连接的出口；具体匹配维度以设备安装版本为准，不应推断为整台设备所有目的地址固定同一出口。

- 两台 LAN 设备可能被分到同一出口，这不代表负载均衡失效；用多次新连接并结合 `mwan3 status`、规则计数和实际出口观察。
- 若临时关闭 sticky 后重复访问，还应建立新连接；已有连接不会因关闭 sticky 自动迁移。验证完成后将 sticky 恢复为 `1`：

```sh
uci set mwan3.default_rule.sticky='0'
uci commit mwan3
/etc/init.d/mwan3 restart
```

日志：

```sh
logread -e mwan3
```

预期效果（未在真机验证）：电信故障被检测后，`mwan3 status` 中 wan 变 offline，负载均衡/主备策略的新连接转向移动；单出口策略不会自动改走另一条线路，已有连接也可能需要重建。`interval 5s × down/up 3` 只是探测间隔基准，实际时间还受探测超时和链路事件影响，不能保证 15 秒。移动侧同理。

## 7. 常用调整

切换默认策略（负载均衡 ↔ 主备）：

```sh
uci set mwan3.default_rule.use_policy='failover'   # 或 balanced
uci commit mwan3
/etc/init.d/mwan3 restart
```

按目的网段分流（示例：某网段固定走移动，规则自上而下匹配）：

```sh
uci set mwan3.to_mobile=rule
uci set mwan3.to_mobile.dest_ip='203.0.113.0/24'   # 换成实际网段
uci set mwan3.to_mobile.use_policy='mobile_only'
uci reorder mwan3.to_mobile=0
uci commit mwan3
/etc/init.d/mwan3 restart
```

> `uci reorder mwan3.to_mobile=0` 把新规则放到最前面，避免被全匹配的 `default_rule` 遮住；已有更具体规则时应按优先级调整。规则顺序即匹配顺序，`default_rule` 必须保持为最后一条规则。LuCI 里也可拖动排序。

临时停用 mwan3（恢复普通路由，电信优先，因为 metric 10<20）：

```sh
/etc/init.d/mwan3 stop
```

## 8. LuCI 网页管理

浏览器打开 `http://192.168.199.1` → **网络 → 负载均衡（mwan3）**：
接口/成员/策略/规则均可图形化编辑，状态页实时显示各线路在线情况与流量分担。
上文 UCI 配置与页面完全等价，改完点“保存并应用”即可。

## 9. 注意事项

- **本文的 mwan3 策略只覆盖 IPv4**。两 WAN 的 `ipv6=auto` 允许协商 IPv6，但是否获取地址取决于运营商；IPv6 流量不由本文策略分担。若需纯 IPv4，关闭两条 PPPoE 的 IPv6 后，还要在 LuCI 检查并停用独立 `wan6` 等 DHCPv6 接口、LAN 的 IPv6 通告/分配及其他 IPv6 来源，保存应用并确认设备和客户端没有 IPv6 默认路由。仅设置 `wan.ipv6='0'` 不足以关闭现有 `wan6`。
- **负载均衡与 Open-Box 都会写 ip rule**。建议先按本文验证 MWAN 正常，
  再安装 Open-Box；装完执行 `ip rule show` 核对优先级，Open-Box 面板
  “路由诊断”也会提示冲突规则。两者叠加的完整验证需在实机进行。
- 个别运营商绑定光猫 MAC 或限制并发会话：若某条拨不上，检查账号是否
  允许路由模式拨号（必要时让运营商解绑）。
- 两条宽带同时在线时，入站端口映射（UPnP/手动）只在对应 WAN 生效，
  对外服务建议固定走某一条（用 mobile_only/telecom_only 规则）。
- 升级前独立备份网络、防火墙和 mwan3 配置，并使用设备对应的 iStoreOS 保留配置升级流程；升级后重新核对配置和网口，不能仅凭一个命令选项保证保留。全新刷机需从第 0 步重新检查并配置。
