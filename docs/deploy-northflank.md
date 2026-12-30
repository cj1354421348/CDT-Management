# 部署到 Northflank（Sandbox 免费计划）

本文记录把 CDT-Management 部署到 Northflank 的完整步骤。目标是使用 **Sandbox 免费计划**（需要绑定支付方式验证，额度内 $0），以 Docker 镜像方式运行，数据落到 **Turso（libSQL）远程数据库**，因此不需要持久卷。

> 说明：Sandbox 官方定位偏开发/测试，额度为每月最高 $20 资源，页面标注 “No unexpected charges”。官方文档没有明确写“达到 $20 后是停机还是仅限制扩容”，本指南通过选择较低规格并留出余量来避免触顶；正式使用前可开工单确认超限行为。

## 1. 选型与规格

- **部署方式**：推荐使用 GitHub Actions 已构建好的 GHCR 镜像，不在 Northflank 上重复构建。
  - 镜像：`ghcr.io/cj1354421348/cdt-management:latest`
  - 稳定版本可改用具体 Release 标签：`ghcr.io/cj1354421348/cdt-management:vX.Y.Z`
  - `:dev` 只用于测试，不建议长期使用
  - 仓库的 GHCR package 目前是公开的；如果验证镜像时提示无权限，在 Northflank 添加 Registry credentials（GitHub PAT，至少 `read:packages`）
- **计算规格**：`nf-compute-50`（0.5 vCPU / 1GB 内存，约 $12/月）
  - 不挂持久卷，没有卷费用；出网流量另计，整体在 $20 额度内有余量
  - 更省可用 `nf-compute-20`（0.2 vCPU / 512MB，约 $5.4/月），但调度器和页面操作可能偏紧
  - 不建议 `nf-compute-100-1`（1 vCPU / 1GB，约 $18/月），叠加流量后余量很小
- **实例数**：固定 **1 个实例**。项目使用 SQLite 方言 + 单写者模型，不能横向扩容
- **区域**：尽量选靠近 Turso 数据库的区域。例如 Turso 库在 `aws-us-east-2` 时，Northflank 可选 `us-east-ohio`；如果改用亚洲区 Turso，再选 `asia-east`（香港）、`asia-southeast`（新加坡）或 `asia-northeast`（东京）。项目区域创建后不能修改
- **计划**：Sandbox（2 个 service、2 个 job、1 个 database）
- **数据库**：Turso 免费计划。CDT 的读写量对单用户面板很小，免费额度足够；注意免费额度是每月重置，不是无限

> 架构说明：Turso 使用的 `libsql` 原生包目前只为 Linux x86_64、Windows、macOS 提供 wheel。Northflank 常规实例是 x86_64，可直接使用；Linux arm64 镜像会跳过该依赖，继续使用本地 SQLite（需要持久卷）。如果 Northflank 控制台能选架构，请选 x86_64/amd64。

## 2. 部署前准备

1. 一个 Northflank 账号，并按要求添加支付方式（Sandbox 也需要，用于身份验证）
2. 能访问 GHCR 镜像，或准备好 GitHub 仓库授权（如果改用 Git 构建）
3. 管理员密码（至少 8 位，建议强密码）
4. 一个 Turso 数据库（`libsql://...` 地址）和对应数据库的 Auth Token
5. 一个固定的 `CDT_MASTER_KEY`（32 字节密钥的 base64，或 64 位十六进制）。**生成一次后固定保存**，之后所有加密凭据和登录 Cookie 都依赖它；丢了或换掉会导致旧凭据解不开、登录态失效，甚至无法登录面板
6. 可选：自己的域名；不绑定则使用 Northflank 自动分配的 `*.code.run` 地址和 HTTPS 证书

生成 `CDT_MASTER_KEY` 的示例（任选一种，在本机执行后只保存到密码管理器/Northflank Secret）：

```bash
openssl rand -base64 32
```

或：

```bash
python -c "import secrets,base64;print(base64.b64encode(secrets.token_bytes(32)).decode())"
```

> Turso Auth Token 和 `CDT_MASTER_KEY` 都是敏感值：不要写进仓库、截图或聊天记录，只填 Northflank 的环境变量/Secret。

## 3. 创建项目

1. 登录 Northflank Dashboard，选择 **Create project**
2. 填写项目名，例如 `cdt-management`
3. 选择靠近 Turso 数据库的区域（如 Turso 在 `aws-us-east-2` 时选 `us-east-ohio`；亚洲区 Turso 则选 `asia-southeast` 等）和 Sandbox 计划
4. 创建项目

## 4. 创建 Service

1. 进入项目，点击 **Create new → Service → Deployment**（外部镜像用 Deployment，不需要 Combined）
2. **Basic**
   - 名称：`cdt-management`（创建后不能改）
3. **Deployment / Image**
   - 选择外部镜像 / Container registry（External image）
   - 镜像地址：
     ```
     ghcr.io/cj1354421348/cdt-management:latest
     ```
   - 如果 Northflank 无法验证公开镜像，添加/选择 Registry credentials
4. **Resources**
   - 计划：`nf-compute-50`（0.5 vCPU / 1GB）
   - 实例数：`1`
5. **Networking**
   - 添加端口：
     - 名称：`http`（不超过 8 个字符，字母开头）
     - 协议：`HTTP`
     - 内部端口：`8080`
     - 勾选 **Public**
   - 创建后会得到 `https://...code.run` 地址，HTTPS 自动配置
6. **Environment**（运行时环境变量）

   | 变量 | 值 | 说明 |
   | --- | --- | --- |
   | `CDT_DATA_DIR` | `/data` | 仅存放日志等运行期文件（数据库直接走 Turso），不需要持久卷 |
   | `CDT_LISTEN_PORT` | `8080` | 与容器内端口一致 |
   | `TZ` | `Asia/Shanghai` | 时区 |
   | `TURSO_DATABASE_URL` | `libsql://你的数据库.turso.io` | Turso 数据库地址；设置后启用 Turso |
   | `TURSO_AUTH_TOKEN` | `[Turso 数据库令牌]` | Turso 数据库 Auth Token，填 Secret，不要明文提交到仓库 |
   | `CDT_MASTER_KEY` | `[32 字节密钥的 base64]` | 主密钥，替代 `/data/master.key`；必须固定并备份 |
   | `CDT_BRAND` | `CDT-Management` | 可选，面板名称 |
   | `CDT_REPO` | `cj1354421348/CDT-Management` | 可选，检查更新用仓库 |

   首次初始化可选二选一：

   - **方式 A（推荐）**：不填管理员变量，启动后打开页面走首次初始化向导
   - **方式 B**：填 `CDT_ADMIN_USERNAME` 和 `CDT_ADMIN_PASSWORD`（≥8 位），应用首次启动时自动创建管理员；初始化完成后建议从环境变量里删掉

   不要设置 `CDT_DRY_RUN=1`。

   > `CDT_MASTER_KEY` 必须长期保持不变。后续换主机、重建服务时继续填同一个值；如果只保留了 Turso 数据而丢失了这把密钥，数据库里加密的 AccessKey Secret、DNS Token、通知密钥等将无法解密，只能重新录入。

   > 已有本地数据要迁到 Turso：先在旧实例的 **设置 → 备份** 导出加密备份，新实例连上 Turso 启动后再导入恢复。备份恢复会用新实例当前的 `CDT_MASTER_KEY` 重新加密敏感字段，不需要把旧的 `master.key` 文件带过来；但备份口令要自己保存好。

7. **Advanced → Health checks**
   - 协议：`HTTP`
   - 端口：`8080`
   - 路径：`/api/health`
   - 初始延迟：`20` 秒
   - 周期：`30` 秒，超时：`5` 秒，失败阈值：`3`
   - 可按需要同时添加 readiness 和 liveness，路径都用 `/api/health`

8. **不需要 Persistent volume**
   - 不要给本服务挂卷。应用不创建本地数据库文件，所有读写直接走 Turso；数据始终在 Turso
   - 容器临时层只放日志等可丢弃文件，丢失不会影响 Turso 里的数据
   - 如果你临时不用 Turso、改回本地 SQLite，则必须另挂 `/data` 持久卷；不要在没有卷的情况下直接取消 Turso 环境变量，否则每次重部署都会丢数据

9. 点击 **Create service**，等待部署状态变为运行中/健康

### 关于 /data 目录

- 镜像的 Dockerfile 没有设置 `USER`，容器入口脚本先以 root 修正 `/data` 属主为 `10001:10001`，然后降权运行应用
- 不挂卷时 `/data` 仍在容器可写层，入口脚本会正常创建并授权；保持默认镜像用户和入口脚本即可
- 不要覆盖容器启动命令/入口，也不要把运行用户改成非 root；如果日志出现 `/data` 权限错误，先检查是否改了镜像用户或挂载路径

## 5. 首次访问与验证

1. 在服务 Overview / Networking 里复制公网地址（形如 `https://http--cdt-management--...code.run`）
2. 打开地址：
   - 未设置管理员环境变量：按页面引导创建管理员账号
   - 已设置：用环境变量中的账号密码登录
   - 首次启动会执行 Turso 建表/迁移；若健康检查一直不通过，先看服务日志里的 Turso 地址、Token 和 `CDT_MASTER_KEY` 是否填对
3. 验证健康接口（在任意终端执行）：
   ```bash
   curl -fsS https://你的服务地址/api/health
   ```
   预期返回类似：
   ```json
   {"status":"ok","version":"2.0.8"}
   ```
4. 进入面板后，到 **设置 → 常规设置 → 对外访问地址** 填写实际访问地址（如 `https://你的服务地址`），这样流量探针的一键命令才能拼出正确地址

## 6. 自定义域名（可选）

1. 在 Northflank 账号设置的 **Domains** 页面添加主域名，按提示添加 TXT 记录完成验证
2. 添加子域名（如 `cdt.example.com`），按提示配置 CNAME 记录
3. 回到服务 **Configure → Networking → 对应端口 → Custom domains & security rules**，选择该子域名并保存
4. 证书由 Northflank 自动配置
5. 面板里把 **对外访问地址** 改成自定义域名地址

## 7. 升级

1. 升级前在面板 **设置 → 备份** 导出加密备份（业务数据、配置等都会包含；备份口令自己保存）
2. 修改镜像标签到新版本（如 `:vX.Y.Z`）并重新部署；Turso 数据和环境变量保持不变
3. 若继续使用 `:latest`，在 Northflank 里手动触发重新部署/拉取最新镜像后再确认版本号
4. 确认服务健康、`/api/health` 返回正常、面板数据和定时任务正常

## 8. 备选：从 Git 仓库构建（Combined service）

如果不想用 GHCR 镜像，也可以让 Northflank 直接构建本仓库：

1. **Create new → Service → Combined**
2. 连接 GitHub 仓库 `cj1354421348/CDT-Management`，选择分支（`main` 或 `dev`）
3. Build options：选择 Dockerfile，路径 `/Dockerfile`，上下文 `/`
4. Networking：公开 HTTP 端口 `8080`
5. Resources：`nf-compute-50`，实例数 `1`
6. 环境变量（Turso 三项 + `CDT_MASTER_KEY`）、健康检查按第 4 节配置；不需要持久卷
7. 创建后会执行构建，首次构建时间会长一些，并消耗构建资源

日常使用仍推荐 GHCR 镜像方式，构建由 GitHub Actions 完成，Northflank 只负责运行。

## 9. 成本与注意事项

- Sandbox 每月最高 $20 资源额度；建议在 Northflank 账号 Billing 页面设置账单提醒（例如 $15），并定期查看 Usage
- 只运行 1 个实例，不要开启横向扩容或自动扩缩容
- 不挂持久卷，省掉卷费用；容器临时文件（日志等）重启即清
- Turso 免费额度有每月读写/存储上限，超限会失败而不是自动扣费；CDT 单用户用量很小，但大量备份/日志同步仍会消耗读写。可以在 Turso 控制台查看用量
- `CDT_MASTER_KEY` 与 Turso 数据必须成对保留：迁移或恢复时继续使用同一把 `CDT_MASTER_KEY`，或用面板自带的加密备份迁移
- `TURSO_AUTH_TOKEN`、`CDT_MASTER_KEY` 只放 Northflank 环境变量/Secret；定期轮换 Turso Token 时，更新 Northflank 后重新部署即可（不要轮换 `CDT_MASTER_KEY`，除非你准备好重新录入所有加密凭据）
- Sandbox 没有生产 SLA；Northflank 明确要求绑卡验证身份，免费额度规则以后可能调整

## 参考文档

- [Northflank 定价](https://northflank.com/pricing)
- [从容器镜像部署](https://northflank.com/docs/v1/application/run/run-an-image-from-a-container-registry)
- [计算计划与配额](https://northflank.com/docs/v1/application/billing/resource-plans-and-quotas)
- [添加并验证域名](https://northflank.com/docs/v1/application/getting-started/add-a-and-verify-domain)
- [健康检查 API 字段参考](https://northflank.com/docs/v1/api/project/services/get-service-health-checks)
- [Turso 快速开始](https://docs.turso.tech/quickstart)
- [Turso 数据库令牌](https://docs.turso.tech/features/database-tokens)
- [Turso 文档](https://docs.turso.tech/)
