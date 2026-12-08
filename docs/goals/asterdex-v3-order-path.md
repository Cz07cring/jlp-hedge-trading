# 目标：修复 AsterDex 下单路径（迁移到 v3 / EIP-712）

状态：账户 1 已恢复交易；账户 2、3 待用户自行迁移配置 · 分支：`feat/asterdex-v3-eip712`

## 0. 进展（2026-12-09）

| 阶段 | 状态 | 证据 |
|---|---|---|
| P0 代码基线 | 完成 | 提交 `478b5a8`：去掉 `removeprefix`，仓库 `utils/signer.py` 与服务器一致（sha256 `3d98aa47…`）。旧提交 `c5a345b` 在 3.8 下有 4 个测试失败。 |
| P0 持仓模式修复 | 完成（仅本地和验证目录） | 提交 `6fc30fe`：按账户实际持仓模式决定 `positionSide`/`reduceOnly`。19 个测试在本地 CPython 3.8.20（依赖版本与服务器相同）和服务器 Python 3.8.19 上都通过。 |
| P1 离线校验 | 账户 1 通过；账户 2、3 未迁移 | 账户 1：`chain=evm`，地址格式正确，私钥推导地址 = `signer_address`，路由 `v3/evm`。 |
| P2 只读校验 | 账户 1 通过 | `GET /fapi/v3/balance`、`positionRisk`、`positionSide/dual`、`multiAssetsMargin` 均成功；签名 POST `/fapi/v3/listenKey` 被接受。 |
| P2 空跑 | 账户 1 通过 | 使用新代码、真实模式查询；下单 POST 在本地拦截未发送：开空不带 `positionSide`/`reduceOnly`，平空带 `reduceOnly=true`。 |
| 生产代码 | 已替换（用户批准"都上"） | 22:13 替换 `clients/asterdex_client.py` 为 `6fc30fe` 版（sha256 `f68a56cd…`），生产目录内 19 个测试通过。备份 `/home/ubuntu/backup-jlp-6fc30fe-20261208221305/`（含当时的 `accounts.json`）。 |
| P5 重启 | 完成 | 2026-12-08 22:13:07 `pm2 restart 11`（restarts 72→73）。3 分钟内 `POST /fapi/v3/order` 200 共 113 次、非 200 为 0；SOLUSDT 拆单 82.99 全部成交，ETHUSDT 0.086 成交。账户 1 仓位：SOL −82.99、ETH −0.566、BTC −0.025，无挂单。 |
| P4 小额下单 | 由 P5 实盘结果替代 | — |
| P3 账户 2、3 | 用户自行处理 | 仍为 solana，`POST /fapi/v1/order` 继续 404（快速失败，不重试）。改好配置后需要再次 `pm2 restart 11` 才会生效。 |
| P6 收尾 | 完成 | 已删除服务器 `verify-6fc30fe`、`deploy-staging-c5a345b`、`accounts-edit` 和一个空备份目录。其余备份保留。 |

## 1. 背景与现象

- 服务进程：pm2 `jlp-trader`（id 11），服务器 `129.226.4.2`，工作目录 `/home/ubuntu/jlp套利/jlp-hedge-trading`。
- 现象：`POST /fapi/v1/order` 返回 HTML 404，客户端重试 3 次后失败，策略下单全部失败。日志保留的时间范围内每次下单都是 404，没有成功的下单。
- 原因：`config/accounts.json` 里三个账户的 `asterdex.chain` 都是 `solana`，客户端据此选择 v1 + HMAC 路径。
- v3 签名和路由代码已经写好（分支 `feat/asterdex-v3-eip712`，提交 `c5a345b`），但配置没有切换，因此没有生效。

## 2. 目标与验收标准

目标：三个账户都通过 v3 + EIP-712 下单，代码在 Python 3.8 下可运行、可测试。

验收标准（按顺序，任一步失败即停止）：

1. 三个账户的 `chain` 都是 `evm`，`user_address` 是主钱包 EVM 地址（`0x` + 40 位十六进制），`signer_address` 与私钥推导出的地址一致，且与主钱包不同。
2. 代码在服务器的 Python 3.8.19 环境下，全部签名相关测试通过（`tests/test_asterdex_v3_signing.py`）。
3. 每个账户的只读请求 `GET /fapi/v3/balance` 和 `GET` 仓位接口都成功返回。
4. 经批准的小额下单验证：`POST /fapi/v3/order` 返回 200，并且订单状态可以用只读接口查到。
5. 经批准重启 pm2 11 后，日志中的下单请求走 `/fapi/v3/order`，没有 404，没有签名错误。

## 3. 非目标（第一阶段不做）

- 配置模型重构（例如把 `chain` 和路由解耦）。
- 密钥外移（环境变量或单独文件）。第一阶段私钥继续写在 `accounts.json`，权限 600。
- 策略层重构、再平衡逻辑调整。
- 推送到 GitHub。未经明确要求不推送。

## 4. 已确认的事实

**Aster v3 文档（Futures V3, EN）：**

- `user`：主钱包地址（Master account wallet address），文档示例全部是 EVM 格式（`0x`，chainId 1666）。文档没有明确写 Solana 地址是否可用，按当前设计应使用 EVM 地址。
- `signer`：API 钱包地址，对应的私钥签名。
- 签名：参数按插入顺序做 URL 编码，拼成 `msg`；EIP-712 域为 `AsterSignTransaction` / `1` / chainId `1666` / verifyingContract 零地址；类型 `Message{msg: string}`；签名以 `signature` 参数附加。
- `nonce`：微秒，必须在服务器时间 60 秒以内，不能重复。
- 双向持仓（Hedge Mode）：必须带 `positionSide`（LONG/SHORT），不能带 `reduceOnly`。
- 入金要求：USER_DATA 和 TRADE 接口要求主钱包已入金，否则返回 `-5050`。README 写明该要求自 2026-09-01 00:00 UTC 起生效。
- README 说明：自 2026-03-25 起不再支持新建 V1 API key，已有 key 仍可用。但线上 `POST /fapi/v1/order` 返回 404，与文档说明存在冲突，v1 路径不作为修复方案。

**服务器：**

- Python 版本：3.8.19（`/home/ubuntu/anaconda3/envs/bwb`）。
- `utils/signer.py` 第 215 行原先使用 `str.removeprefix`（Python 3.9+），在服务器上会签名失败。已在服务器上改为兼容写法，备份在 `/home/ubuntu/backup-signer-20261208215546/`。**本地仓库尚未同步这个修复。**
- 账户 1：`user_address` 格式正确，私钥格式正确，`signer_address` 与私钥推导地址一致。离线路由为 `v3` / `evm`。只读 `GET /fapi/v3/balance` 成功（35 行）。非零余额：JLP 3173.549，USDT 5605.683。
  - 持仓模式：**单向**（`dualSidePosition=false`）。
  - 多资产保证金：开启（`multiAssetsMargin=true`）。USDT `availableBalance`（约 14022）大于 `balance`，是因为可用额度计入了 JLP 抵押价值，不是数据错误。
  - 开放仓位（2026-12-09 查询）：ETHUSDT −0.480（BOTH），BTCUSDT −0.020（BOTH）。此前记录的"开放仓位 0"是检查脚本取错字段导致的误报。
- 账户 2、3：仍是 `solana` 配置（HMAC 的 `api_key`/`api_secret`），`user_address` 是 Solana 地址，尚未迁移。
- 服务器上的代码不是 git 仓库，与本地提交 `c5a345b` 只差上面那一行修复。

## 5. 已确认的设计决定

| 编号 | 决定 |
|---|---|
| D1 | 第一阶段范围只限下单路径。大重构另立项。 |
| D2 | Python 3.8 为测试基准，代码禁止使用 3.9+ 语法和标准库方法。 |
| D3 | 本地仓库 `feat/asterdex-v3-eip712` 为代码真源。服务器只保留运行配置和密钥。服务器上的修复必须回写到仓库。 |
| D4 | 第一阶段密钥保持现状，写在 `accounts.json`，权限 600。 |
| D5 | ~~按双向持仓实现~~ **已被事实推翻**：账户 1 实测为单向持仓（`dualSidePosition=false`）。改为客户端在第一次 v3 下单前查询持仓模式并缓存：单向不发 `positionSide`、保留 `reduceOnly`；双向发 `LONG/SHORT`、不发 `reduceOnly`，收到 `BOTH` 拒单。模式查询失败则拒单并下次重试；`-4061` 清缓存。 |
| D6 | 本文档放在仓库 `docs/goals/`，不提交，等确认后再提交。 |

## 6. 需要改动的代码

| 位置 | 现状 | 需要的改动 |
|---|---|---|
| `utils/signer.py` 第 215 行 | 已完成（`478b5a8`），仓库与服务器一致 | — |
| `clients/asterdex_client.py` 第 146 行 | `api_version = "v1" if chain == "solana" else "v3"` | 第一阶段保持不变，只通过配置切换 `chain` |
| `clients/asterdex_client.py` `place_order` | 已完成（`6fc30fe`）：按实际持仓模式决定参数，新增 `get_dual_side_position()` | 替换到生产（需批准，见第 8 节） |
| `config/settings.py` `is_hmac_mode` | `chain` 为 `evm` 时走 EIP-712 | 保持；补充测试覆盖 |
| `tests/test_asterdex_v3_signing.py` | 11 个测试，需 `eth_account`、`web3` | 在 3.8 环境下安装依赖并通过；必要时固定兼容版本 |
| 服务器 `config/accounts.json` | 账户 1 部分迁移，账户 2、3 未迁移 | 三个账户都补齐 EVM 字段，删除 `api_key`、`api_secret` |

## 7. 阶段计划

- **P0 代码基线**
  - 把服务器上的 3.8 兼容修复回写到仓库。
  - 建立 Python 3.8 测试环境（与服务器一致或等价），安装依赖。
  - 在 3.8 下跑完整签名测试，修复兼容性问题。
- **P1 离线校验**：三个账户的配置格式、地址、私钥推导检查，路由为 `v3` / `evm`。
- **P2 只读校验**：每个账户 `GET /fapi/v3/balance` 和仓位接口成功。
- **P3 账户 2、3 迁移**：提供 EVM 字段后，按 P1、P2 校验。
- **P4 小额下单验证**：需要你单独批准。验证 `POST /fapi/v3/order` 的参数顺序和签名（文档示例把 `nonce`、`signer` 放在最后，我们的代码放在最前，需要用真实请求确认）。
- **P5 重启**：需要你明确回复"批准重启"。重启后观察日志，确认下单走 v3。
- **P6 收尾**：删除服务器上的临时目录（`/home/ubuntu/accounts-edit`、`/home/ubuntu/deploy-staging-c5a345b`）；整理备份目录；将服务器修复同步到仓库并提交（需你确认）。

## 8. 风险

- **重启即可能真实下单**：策略重启后会按仓位做再平衡。账户 1 当前有 ETH、BTC 空单，策略会按目标对冲量补差额。
- **意外重启**：账户 1 配置已是 `evm`。生产代码替换为 `6fc30fe` 后，pm2 任何一次自动重启都会让账户 1 真实下单。因此替换生产代码与重启应一起批准、一起执行。
- **账户 2、3 仍为 solana**：重启后它们继续 404（新代码会快速失败，不再重试）。可选择在迁移前把它们设为 `enabled: false`。
- **私钥泄露**：之前贴在对话中的那组值已经泄露，且曾被写入账户 1 的 `api_key`/`api_secret`。备份 `backup-accounts-20261208214246-before-evm` 中含有这组值。需要在 Aster 作废并重新生成 API 钱包私钥，并清理或加密相关备份。
- **文档与代码的参数顺序差异**：已基本排除。GET 和签名 POST（`/fapi/v3/listenKey`）都被接受，说明当前顺序在请求体里也有效。下单接口本身仍需 P4 或重启后的日志最终确认。
- **账户 2、3 未迁移**：在迁移前，它们重启后仍会 404。
- **Python 3.8 兼容性**：依赖版本可能与 3.8 不兼容，需要在 P0 确认。
- **USDT 余额字段**：已解释（多资产保证金计入 JLP 抵押），不是风险。

## 9. 待决问题

1. 账户 2、3 的主钱包 EVM 地址、API 钱包地址和私钥（私钥由你在服务器上填写）。
2. ~~三个账户的持仓模式~~ 不再需要人工确认：客户端会自动查询。账户 2、3 迁移后同样适用。
3. 之前泄露的私钥是否已在 Aster 作废并重新生成。
4. 是否批准 P4 的小额下单验证，以及具体的金额和交易对上限。
5. 重启的批准（P5），并同时批准把 `clients/asterdex_client.py` 替换为 `6fc30fe` 版本。
6. 重启前账户 2、3 是保持 `enabled: true`（继续 404）还是暂时设为 `enabled: false`。
