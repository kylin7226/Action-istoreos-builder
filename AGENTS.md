# AI 编码说明

本文件供 AI 编码工具和开发者在本仓库工作时阅读。面向使用者的说明见 [README.md](README.md)，双 PPPoE 多出口的设备侧配置见 [docs/multiwan.md](docs/multiwan.md)。

## 项目概述

- 用官方 iStoreOS ImageBuilder（目标 `rockchip/armv8`，profile `cyber_cyber3588-aib`）组装 Cyber3588-AIB 固件。本仓库只包含配方、叠加文件和构建脚本，不修改也不编译上游源码。
- 设备没有 WiFi 和蜂窝模块，不需要 RAID、SMB。固件保留 Docker、NFS、PPPoE、NPU/GPU/VPU 内核驱动和风扇驱动。
- 每次构建发布两个 Release：按日期命名的历史版本（不覆盖）和滚动更新的 `firmware`。

## 设备上已确认的事实

以下结论来自设备上的命令输出，修改配方和文档时以此为准，不要只凭设备树推断。

### 网口

| 接口 | 网卡 | 驱动 | 设备上的用途 |
|---|---|---|---|
| `eth0` | Intel I226 | `igc`（`kmod-igc`） | `wan`，第一条 PPPoE |
| `eth1` | RTL8125B | `r8169`（`kmod-r8169`） | 第二条 PPPoE，设备上接口名为 `WAN2` |
| `eth2` | RTL8125B | `r8169`（`kmod-r8169`） | `lan` |

- 设备有三个网口。官方的设备树只描述了两块 RTL8125B，Intel 网卡是 PCIe 自动识别的，不在设备树里。
- 官方 profile 的默认包里有 `kmod-r8169`，没有 `kmod-igc`。`kmod-igc` 必须写在 `recipe/packages-add.txt` 和 `scripts/build-support.py` 的 `DRIVERS` 里，否则全新刷写后 `eth0` 没有驱动。
- 外壳上各个物理口对应哪个 `eth` 尚未确认。
- 上面“设备上的用途”是用户在设备上配置的结果，固件本身不写入这些配置。

### 风扇

- 风扇由 `kmod-hwmon-pwmfan` 驱动，hwmon 名称为 `pwmfan`；`pwm1`（0–255）是 PWM 指令，不是 RPM，设备反馈的 `pwm1_enable` 为 1。实际转速需查看驱动提供的 `fan1_input` 等读数。
- 内核是否自动调速以及风扇与温区的关联仍需检查设备运行态，不能只凭设备树或 cooling_device 列表断言；配方不能承诺安装驱动即有自动控温。
- 固件内置 `fan-control` 每 10 秒读取类型以 `-thermal` 结尾的芯片温区，取最高温度；PWM 档位为低于 45 °C 时 80、45–60 °C 时 128、60–70 °C 时 180、70 °C 及以上时 255，降档迟滞 5 °C。任一读数无效或温区集合变化时请求 255；停止或可捕获的终止信号退出时尝试恢复 255，写入失败必须报错，不能宣称已全速。SIGKILL、断电和节点故障不在恢复保证内。改档位时同步更新 README 和回归测试。
- `pwm1` 的数值可以直接写入并读回（设备上确认）。“数值越大转速越高、255 为全速”是用户指定的设定，还没有用转速读数确认；PWM 80 是否可靠起转和 `fan-control` 整体也未真机验证。
- 用户反馈的 cooling_device 列表只有风扇和 GPU；这不能证明 CPU 没有节流或热保护。

## 仓库结构

| 路径 | 作用 |
|---|---|
| `.github/workflows/build.yml` | 构建流程：校验输入、下载并校验 ImageBuilder、注入外部包、构建镜像、校验产物、发布 |
| `recipe/packages-add.txt` | 要额外安装的包，文件头注释说明了四种包来源 |
| `recipe/packages-remove.txt` | 要剔除的包，含防御性条目（包当前不在镜像里，将来官方加入时自动剔除） |
| `scripts/build-support.py` | `configure` 校验参数和配方并生成包清单；`collect` 校验镜像和包清单并整理发布文件 |
| `scripts/publish.sh` | 创建日期 Release，更新滚动 `firmware` Release |
| `scripts/extract-samwaf.py` | 从官方压缩包中取出 SamWaf 主程序 |
| `files/` | 构建时叠加进固件的文件：SamWaf 服务、控制脚本、LuCI 页面、访问控制，Open-Box 首启端口脚本，风扇温控服务，以及设备端的第三方软件源配置 |
| `tests/test_project.py` | 配方、构建辅助脚本、发布脚本、`samwafctl` 和 `fan-control` 的测试 |
| `tests/samwaf.test.js` | LuCI SamWaf 页面的回归测试 |
| `tests/runtime_stub.py`、`tests/preview.py` | 测试用的模拟环境；`preview.py` 可在浏览器里预览 LuCI 页面 |

## 必须遵守的约束

### 只改本仓库

不修改上游 iStoreOS、OpenWrt 源码。需要设备或上游的信息时，给用户可在设备上执行的只读命令，由用户运行后反馈结果，不要靠读源码推断。

### 保留的功能

以下功能是用户明确要求保留的，精简固件时不能动：

- Docker：默认包含在固件里，容器相关的包不参与精简。
- NFS 和 PPPoE。
- 三个网口的网卡驱动：`kmod-igc`、`kmod-r8169`。
- NPU、GPU、VPU 的内核驱动和风扇驱动。

### 网络默认值

- 全新刷写后 LAN 地址默认是 `192.168.199.1`。
- 设备上已有的网络配置在升级时保留，不被覆盖。
- 网口与接口的对应关系沿用官方配置，不自行修改。设备侧双 WAN 文档必须先确认 LAN 桥不包含拟用作 WAN 的端口，不能把用户当前拓扑当作出厂默认。

### 增删软件包

- 所有剔除项都要写在 `recipe/packages-remove.txt`，不能只改 workflow 里的包清单。
- 不能剔除保留包的硬依赖，否则构建时包管理器会报冲突。已确认的几组：
  - `luci-theme-bootstrap` 是 `luci-light` 的依赖；
  - `kmod-drm` 是 `kmod-rknpu` 的依赖；
  - `libsensors5` 是 `lm-sensors` 的依赖；
  - `kmod-lib-raid6` 经 btrfs 被 Docker 依赖。
- 新增保留包之前，先确认它的依赖不在剔除清单里。
- 包不在官方 ImageBuilder 中时，按来源处理：
  - **dllkids feed**：把包名加入 `build.yml` 中“Check profile and fetch signed third-party packages”步骤的 `supported` 列表，构建时会按签名索引下载并校验。
  - **官方 OpenWrt release**：在“Fetch pinned OpenWrt mwan3 packages”步骤写明相对路径、版本和整文件 SHA256。哈希要在官方服务器和清华镜像上交叉核对。校验失败时，先确认官方是否在不改版本号的情况下重新发布了文件，再按最新文件更新哈希。
- 添加或修改固定哈希后，同步更新 `tests/test_project.py` 中对应的检查。

### 凭据

宽带账号、密码和其他凭据只能在设备上填写，不写进仓库的任何文件。文档里只放占位符。

### 编译产物

编译出来的二进制文件、软件包不提交进仓库，放到 GitHub Release 里，构建时再下载使用。仓库里只保留文本形式的配置和脚本。

### Workflow

- 推送和定时触发时没有构建参数，布尔开关默认值要写成“不等于 false”来判断，不能写成“等于 true”。
- 只有 `recipe/`、`files/`、`scripts/`、`tests/` 和 `build.yml` 的改动会触发构建；改 `README.md`、`docs/`、`AGENTS.md` 不会。
- Pull request 只运行测试，不发布固件。

### 发布顺序

不要改变 `scripts/publish.sh` 的顺序：先创建日期 Release（标签已存在则中止，不覆盖历史），再成功查询并清理滚动 `firmware` 的旧资产、上传更新，远端重新下载并校验精确文件集合及 SHA256 后才标记为最新，最后上传 `ib-source-sha256.txt`。查询、清理或校验失败必须中止，不能吞掉错误。定时任务靠这个文件判断 IB 是否更新；只有成功查询确认没有 `firmware` Release 才当作首次，已有 Release 的标记下载/格式错误不得当作更新。

日期 Release 用于出问题时回滚，只增加，不删除，也不要强制推送改写已发布的历史。

### 设备端脚本

- `uci-defaults` 下的脚本在升级时也可能执行，不是只在首次刷写时运行。这类脚本在修改配置前要检查升级标记 `/etc/uci-defaults/.upgrading`，避免覆盖设备上已保留的配置。`99-lan-ip`、`99-samwaf` 和 `99-fan-control` 都是这么做的。
- `99-fan-control` 在保留配置升级时不启用或启动服务，包括旧固件没有此服务的情况；README 必须说明设备侧检查和手动启用步骤，不能覆盖用户禁用选择。
- SamWaf 升级拒绝 `conf/data/ssl` 本身或内部的符号链接，且在停止原服务之前检查；不能把链接备份当作外盘目标数据备份。替换前记录回滚状态，可捕获信号中断后必须尝试恢复；恢复失败保留备份并明确提示。
- 固件里的命令有限。给 `files/` 下的脚本新用一条命令之前，先在已发布固件的 manifest 里确认该命令存在。`samwafctl` 目前只依赖 busybox 自带命令、`curl`、`jshn`、`jsonfilter`；`fan-control` 只用 busybox 自带命令。

## CI 构建流程

流程定义在 `.github/workflows/build.yml`，共三个任务：

| 任务 | 何时运行 | 内容 |
|---|---|---|
| `test` | 每次运行 | 执行 Python 测试和 Node 测试 |
| `check-upstream` | 仅定时触发 | 比较官方 ImageBuilder 的最新哈希和上次发布时记录的哈希，判断官方是否有更新 |
| `build` | `test` 通过之后 | 下载、构建、校验、发布 |

`build` 任务在 Pull request 中不运行；定时触发时，只有官方 ImageBuilder 有更新才运行。

`build` 任务按顺序执行以下步骤：

1. **校验输入并生成包清单**：运行 `build-support.py configure`，校验构建参数和两份配方，合并出要安装和要剔除的包，准备叠加文件。
2. **安装主机依赖**。
3. **下载并校验 ImageBuilder**：下载官方 ImageBuilder 和它的校验清单，核对通过后解压，并记录实际的校验值。
4. **检查设备型号并获取第三方包**：确认 ImageBuilder 支持本设备的型号，再按签名索引从 dllkids 源下载支持的包，放进 ImageBuilder 的包目录。
5. **获取固定版本的 OpenWrt 包**：mwan3 相关的包按固定版本和哈希下载并校验。
6. **安装 Open-Box**：按固定版本与 SHA256 下载 Open-Box 官方 ARM64 包并校验，解包后叠加进 ImageBuilder 的 `FILES` 目录（其 `.apk` 为 gzip/tar 封装，不是 OpenWrt 25.12 的 ADB 格式，不能进入 apk 索引）。构建参数关闭 Open-Box 时跳过这一步并移除首启脚本。
7. **安装 SamWaf**：下载固定版本，核对官方校验和，确认是静态的 ARM64 程序后放进叠加文件。构建参数关闭 SamWaf 时跳过这一步。
8. **构建镜像**：执行 `make image`，完整日志保存到 `build-logs/`。失败时把日志里的错误摘录写成注解。
9. **校验并整理发布文件**：运行 `build-support.py collect`，检查以下各项，任何一项不满足就失败，不会发布：
   - 镜像和包清单存在且不为空，镜像压缩包完整；
   - 包清单里包含全部要求安装的包，不包含任何要剔除的包；
   - 风扇控制脚本、init 服务和首启脚本都存在且可执行；
   - 开启 SamWaf 时，SamWaf 的程序、服务脚本、控制脚本和它依赖的命令都在镜像里；关闭时镜像里不能有 SamWaf；
   - 开启 Open-Box 时，面板/内核程序和 LuCI 文件都在镜像里且面板服务已启用；关闭时镜像里不能有 Open-Box；
   - 检查通过后生成 `SHA256SUMS.txt`、`build-commit.txt` 等发布文件。
10. **上传临时文件**：固件相关的文件保留 30 天；构建失败时另外保存构建日志，保留 14 天。
11. **发布**：执行 `scripts/publish.sh`，顺序见上文“发布顺序”。

## 开发流程

### 本地环境与测试

需要 Python 3 和 Node.js，不需要下载 ImageBuilder。

```sh
python3 -m unittest discover -s tests -v
node tests/samwaf.test.js
```

提交前两部分都要通过。

### 提交与推送

修改本仓库后，提交和推送要在同一步完成，只提交不推送不算完成。推送到 `origin` 的 `main` 分支。

### 本地测试的范围

本地测试只能验证配方和脚本逻辑：包清单生成、CI 错误诊断/更新检查、发布顺序与失败路径、`samwafctl` 的模拟回滚及中断、`fan-control` 的模拟温区/PWM/迟滞/故障恢复、文档表格和配置示例，以及 LuCI 模拟行为。它不能验证固件能否在设备上正常运行。

以下事项必须在真机上确认，没有确认过就不能写成“已验证”或“实测”：

- 外壳上各个物理口对应哪个 `eth`，LAN 地址；
- PPPoE 拨号和 mwan3 的分流、故障切换；
- 风扇温控（温度升高时转速随之升高）、Docker、NFS、硬件加速；
- SamWaf 的初始密码、升级和密码恢复。

### 构建失败时

- 用户报告 CI 失败时，先查实时的运行列表和各步骤状态，说明是哪一次运行、哪个提交在失败，再开始排查。Actions 页面上看到的可能是旧的失败记录。
- 运行状态和错误注解不需要登录就能查看。`make image` 失败时，脚本会把日志中的错误摘录写成注解，显示在运行页面的步骤下方，先看这里。常见原因是包名不存在、依赖包缺失或固定哈希过期。
- 详细日志需要 GitHub 登录，在用户同意后使用用户已登录的浏览器查看。不要向用户索要账号、令牌或 Cookie，也不要从浏览器里提取。

### 汇报要求

汇报改动时区分三种状态：本地测试通过、CI 构建通过、真机验证通过。没有做的不要写成已完成。
