# 看房搭子房源会员服务

## 会员切换（需单独部署）

微信道具直购有三档商品，分别为 `room_member_week`（7 天）、`room_member_year`（365 天）和 `room_member_lifetime`（永久）。均按次付费，不自动续费。先核对商品和发布凭据、备份数据库并按发布计划停卖旧点数包，再在独立服务设置 `RENT_ROOM_MEMBERSHIP_ENABLED=true`。同时要求原有支付开关、密钥及平台条件就绪。旧端仍可查询历史订单，须更新到会员版才能购买和使用无限权益。

### 同步微信商品和价格

价格取自微信[上传任务查询](https://developers.weixin.qq.com/miniprogram/dev/server/API/VirtualPayment/api_query_upload_goods.html)的 `upload_item.price`（分）。[发布任务查询](https://developers.weixin.qq.com/miniprogram/dev/server/API/VirtualPayment/api_query_publish_goods.html)只有商品和发布状态。两者按任务返回，无法用商品 ID 随时重查完整价目表。服务端按商品保存这两种成功回执，并核对 AppID、OfferID、环境及商品 ID。

1. Compose 将 `RENT_ROOM_MEMBERSHIP_CATALOG_PATH` 指向持久卷的 `/var/lib/rent-room/membership-wechat.json`。使用本次留存的三份上传回执初始化该文件，确保服务用户 10001 可读写。首次回执的 `publications` 为空，此时不会发起购买。不要覆盖已有发布回执或手填金额。
2. 后续改价或新增商品时，每次上传完成后、开始下一次上传前，在对应服务容器内执行 `python -m app.rent_room_catalog upload room_member_week`，将参数替换为本次上传的商品 ID。命令从微信获取回执，同时停用该商品旧的发布确认。按顺序逐次执行。
3. 经授权在微信发布后，立即按本次成功发布的 ID 运行 `python -m app.rent_room_catalog publish room_member_week`。同批多项可追加 ID。微信接口不提供上传与发布之间的版本号，必须确认本次发布已完成，避免重复使用同一 ID 的上一次发布结果。两个命令只读取微信任务和更新本地文件，都不会发布商品。
4. 用请求头 `x-rent-room-capacity-version: 3` 核对 `GET /api/rent-room/catalog` 的 `plans`。目录成功结果最多缓存 15 秒，失败最多 3 秒。下单时跳过缓存，向微信复查最近两种任务。缺少匹配回执、最新报价冲突或查询失败时不签发该笔支付。每笔已建订单保持原价，查单、退款和恢复权益不依赖新价格。

### 在微信公众平台手动发布

微信后台「线上版本」能看到已上架的商品时，批量发布接口仍可能返回 `errcode=0, status=0, publish_item=[]`。这是没有在运行的批量任务。此时按下列步骤替代第 3 步，无须重复发布。单凭空任务或上传成功不能启用购买。

1. 管理员核对目标小程序、OfferID 和正式环境，保存「线上版本」的当前清单。只选会员商品，不导入旧包或开发版本。将清单转换为受控 JSON 文件，根字段为 `appId`、`offerId`（均为字符串）、`env`（数字 0）、`source`（「线上版本」）及数组 `items`。每行保留 `id`、`name`、`publishedOn`（YYYY-MM-DD），将表中元金额精确换算为整数分 `priceFen`。该清单是管理员核对的证据，独立保存在 `onlineListings`。接口发布回执仍保存在 `publications`。
2. 先备份当前目录文件。在服务环境内通过标准输入执行 `python -m app.rent_room_catalog online < /受控路径/online.json`。此命令只更新本地目录，逐项核对微信上传回执和清单，全部匹配后整体替换上次的后台清单。不要把导入命令暴露给客户端，不要写入伪造的批量任务或提交现场数据到 Git。
3. 商品价格仍来自上传回执。下单时重查微信最新任务，发现改价、缺失凭据、接口异常、失败或未结束的任务时拦截。重新采集上传回执会清掉该商品之前的两种发布凭据。微信接口无法按 ID 返回所有现网商品，每次后台改价须重新同步上传回执并核对发布结果。只修改后台而跳过同步会导致本地凭据过时。启用前在隔离环境核对三档目录和签名金额。

### 历史权益与接口

首次启用在事务中创建 `rr_membership_rollout` 记录切换时间。若旧服务已创建 `rr_lifetime_whitelist` 视图，升级时用切换记录替换该视图，不修改原订单。旧容量包和点数包只提供剩余付费点数，迟到的确认和退款按原订单计入。真正付款购买 `room_member_lifetime` 才有永久权益。首次切换后关闭开关只暂停新销售，禁止继续签发旧低价商品或回滚到不识别会员的服务。

v3 目录返回 `plans`。新账号免费 2 点，保留旧包账号的原始赠点与消费记录。周、年可以续购或买断。按微信 `paid_time` 排序，每笔限时购买从付款时刻和原到期时间中较晚者顺延。重复通知不延长，退款后重算。`credits.membership.plan` 为当前有效档位（week、year、lifetime 或 expired），限时会员的 `expiresAt` 为包含续购的最终到期时间（Unix 秒）。

会员有效时 `unlimited` 为真，`freeRemaining` 与 `remaining` 均为 0，新增房源不扣点。旧包余额通过 `paidRemaining` 返回，无旧包时缺省为 0。到期后 `freeRemaining` 为 0，`remaining` 等于剩余付费点数。预留一套房源扣 1 点，取消恢复，确认不重复扣除。已有房源照常查看和编辑。下文为切换前的兼容协议。

`rent-room-api` 是同一服务器上的独立 FastAPI 进程，入口 `app.rent_room_main:app`。Caddy 将 `/api/rent-room/*` 优先路由至该进程，既有 TimeFragment、TestFlight、模型 API 和账本不变。服务不依赖模型或 Supabase，也不保存房源、答案或媒体。

## 产品和数据

`POST /api/rent-room/session` 是登录与容量的唯一身份入口，返回 `{account, token, packs, limit}`。`account` 固定为 SHA-256(AppID + ":" + OpenID)，供客户端本机目录隔离；`token` 是 2 小时的随机令牌，仅驻留客户端内存。后续权益和订单请求复用该令牌，401 后重新登录；支付关闭不影响账号登录或免费容量。客户端构建配置统一为 `WECHAT_API_URL=https://api.keeline.xyz/api/rent-room`。

唯一新购商品 `room_capacity_10`：199 分，增加 10 套容量。v1 小搭预览客户端固定免费 1 套：在登录、权益和订单请求携带 `X-Rent-Room-Capacity-Version: 1`，返回 `limit = 1 + 10 * packs`。新版 v2 则读取服务端配置，详见下文。未携带该头的旧客户端仍返回历史的 `2 + 10 * packs`，兼容旧版登录时的严格额度校验。必须先部署兼容后端，再发布新客户端；此处不自动部署。订单唯一键为微信身份与客户端请求键；平台 `wx_order_id` 也唯一。SQLite 的独立 `rent-room-capacity` 卷持久保存会话和订单；会话密钥加密保存，客户端只收到短期随机令牌。回调和查单重复执行不重复增加权益，已退款订单不能被迟到支付结果恢复。

只有微信查单确认的支付单、正确金额及平台订单号才确认房源包。前端成功回调不发货。已确认付款先持久化，再通知微信发货；通知失败可重试。发货推送验签、解密并校验 AppID 后触发查单，前端或未经验证的通知不能授予权益。未识别的上游状态保留原记录并返回可重试错误。订单保存商品、金额和每包数量快照，旧行迁移为原商品 `house-capacity-10 / 190分 / 10套`，新单采用199分；不改历史金额。发货通知查单仍为未支付/处理中时返回可重试失败，避免丢失发货。

退款通知使用 `RetCode`、`MchRefundId`、`WxRefundId`、`RefundFee` 及原 `MchOrderId / WxOrderId` 校验，独立退款账本幂等记录。缺失结果、账号或平台单号不匹配、退款金额异常都拒绝；失败结果不扣权益；成功部分退款先累计，成功累计达到原支付全额才回收整个10套包。退款先于本地发货时先从微信核对平台支付标识，不补发已退权益。客户端保留超额房源。退款通知遗漏时，后台也会查原支付单：仅status=8（用户侧已收款）、left_fee为数值0、订单号/平台支付单号与下单快照一致、order_fee及paid_fee等于原金额、生产环境env_type=1且支付类型为0/7时回收整包。status=5仅表示商户扣款完成，继续等待；部分退款、缺失或错误类型的剩余金额都保留既有权益。退款单的单号映射无需用于这条原支付单兜底。

查单触发于支付结果轮询、重新登录、恢复购买、权益刷新和发货通知；服务另有每分钟后台补查，无需客户端在线。每轮按检查时间从旧到新最多 10 单，普通补查同单间隔 5 分钟；交互补查总预算 3 秒，后台单轮预算 45 秒，上游失败记录检查时间；交互预算超时改为30秒后重试，避免单笔阻塞后续订单。显式订单查询和发货通知强制查单。服务启动后首轮在一分钟执行，重启后由 SQLite 恢复待处理订单。真实安全推送、iOS 商品价位与商户状态须实际联调，Mock 不证明扣款成功。

## 配置和启用

复制 `.env.example` 新增的 `RENT_ROOM_*` 项至服务器私有环境。`TOKEN_SECRET` 为独立的至少 32 字符随机密钥，不能复用微信 AppKey 或其他产品密钥。`PUSH_TOKEN` 和 43 字符 `PUSH_AES_KEY` 来自微信消息推送配置，采用安全模式。所有配置完成前保持 `RENT_ROOM_PAYMENTS_ENABLED=false`；iOS 另行开通并验证后设置 `RENT_ROOM_IOS_PAYMENTS_ENABLED=true`。不支持在现网混用沙箱凭据；支付 `env` 固定 0。

Compose 默认不发布新端口，仅 Caddy 公网 443；数据库在独立卷 `/var/lib/rent-room/capacity.sqlite3`。Caddy 不依赖新增容量服务的健康状态，容量服务配置或启动失败只影响寻居对应路由。部署新服务和 Caddy 前备份当前 Compose、Caddy 配置和数据卷，按用户授权操作；不要整体覆盖服务器 `.env` 或其他产品数据库。先验证关闭支付时 `/catalog` 返回不可购买，再配置回调并进行小额实单。配置和本地测试完成不代表已部署。

| API | 用途 |
| --- | --- |
| `GET /api/rent-room/catalog` | 价格、容量、商户及 iOS 开通开关 |
| `POST /api/rent-room/session` | `code` 经微信换取身份，返回随机令牌与权益 |
| `GET /api/rent-room/entitlements` | 当前账号已确认房源包与总容量 |
| `POST /api/rent-room/orders` | `requestId`、`productId`、`platform`；价格与数量由服务端固定 |
| `GET /api/rent-room/orders/request/{requestId}` | 仅查询本人订单，核实支付并返回权益 |
| `GET/POST /api/rent-room/wechat/notify` | 微信 URL 校验、加密发货/退款通知 |

请求和响应均不应进入包含令牌、签名、微信登录 code 的业务日志。客户端 API 不接受 OpenID、已购数量或价格作为权益依据。微信后台发布商品、开通 IAP、配置 request 域名和通知 URL 是额外操作，当前 PR 不执行。

### 付款、未付款与文字反馈邮件

独立的 `rent-room-api` 使用 `smtp.163.com:465`，通过验证证书的 TLS 连接发送。发件人、登录账号和唯一收件人都是 `haichao_em@163.com`。在该服务的私有环境文件中配置 `RENT_ROOM_SMTP_AUTH_CODE`，填写 163 客户端授权码。不要将授权码放入 Git、命令参数或日志。使用独立 Compose 时，确认容器能从 `private.env` 读到该变量，更新镜像或配置后只重建此服务。授权码缺省或留空时停止入队和投递，原有待发记录在重新启用后继续处理。

| 事件 | 触发与去重规则 |
| --- | --- |
| 新增付款用户 | 微信查单通过现有校验，订单首次记为已付款。每个账号一封，历史付费、续购、重复回调和重复查单不再通知。 |
| 满 5 分钟未付款 | 从启用后的新订单创建时间起算。每个未付过款的账号最多一封。后台只读复核本次及后续未关闭订单，全部确认仍未付才发送。已付款、已退款或只有已关闭订单时取消。微信结果未知时延后复核。后来首次付款仍会收到付款邮件。 |
| 文字反馈 | 匿名反馈也适用。`message` 去除首尾空白后有内容才发送，按 `requestId` 去重。邮件包含反馈正文及用户选填的评价，纯评分仍按原规则保存。 |

启用时不补发历史记录。业务事务只在 SQLite 的 `rr_mail_outbox` 添加事件引用，后台空闲时每 5 秒检查一次。SMTP 在线程中运行，网络请求期间不持有数据库锁，邮件复核不发货、不修改订单。队列初始化或写入失败会记录警告，业务继续，该次事件可能无法补发。

发送失败后从 30 秒开始指数退避，最长间隔 1 小时。进程中断时，其他进程在 5 分钟租期到期后可重新领取。SMTP 接受后记录完成，若此时进程在写入完成标记前中断，重试仍可能重复投递。相同事件复用同一 `Message-ID`。可按下列只读查询检查待发数量，无须输出反馈或用户标识。

```sql
SELECT kind, count(*) AS pending, min(due) AS next_attempt
FROM rr_mail_outbox WHERE due IS NOT NULL GROUP BY kind;
```

使用 `business_api/tests/test_rent_room_mail.py` 验证三类触发、查单与支付竞态、幂等、服务重启、SMTP 阻塞及失败隔离。真实收件需部署后独立核验。

## 验证

`tests/test_rent_room_capacity.py` 覆盖身份隔离、签名与金额校验、订单与平台单号幂等、重复通知、退款终态、并发连接、持久化与默认关闭。HTTP 上游以 MockTransport/FakeWeChat 隔离，不实际扣款。

边缘配置影响测试：`test_account_routing.py` 的两个配置用例及 `test_real_caddy_routes_public_api_and_blocks_private_planning`；`test_edge_config.py`；`test_puzzle_theme_publish.py::test_content_mount_is_read_only_and_both_hosts_serve_the_same_catalog`。真实 Caddy 用例通过 `CADDY_BINARY` 指向校验过的 2.11.4 二进制，在临时本机端口验证四个目标服务及私有路由屏蔽。

协议依据：[腾讯云开发支付参考](https://github.com/TencentCloudBase/skills/blob/main/skills/cloudbase-wechat-integration/references/virtual-payment.md)、[维护者对自建接入的说明](https://github.com/TencentCloudBase/CloudBase-AI-Toolkit/issues/1132)、[微信查单接口](https://developers.weixin.qq.com/miniprogram/dev/server/API/VirtualPayment/api_query_order)。签名、回调和退款的商户联调需再与微信后台现行契约核对。

## 2026-10-16 联调配置与执行边界

公开配置：AppID `wxf43c7f280c98efca`，OfferID `1450681249`，商品 `room_capacity_10`，199分、每包10套、免费2套。回调 URL 为 `https://api.keeline.xyz/api/rent-room/wechat/notify`，request 合法域名为 `https://api.keeline.xyz`。

在服务器私有环境配置 `RENT_ROOM_APP_SECRET`、`RENT_ROOM_APP_KEY`、独立随机 `RENT_ROOM_TOKEN_SECRET`、消息推送 `RENT_ROOM_PUSH_TOKEN / RENT_ROOM_PUSH_AES_KEY`。密钥不写入仓库、小程序、命令输出或验证报告。消息推送选安全模式，与服务端Token/AESKey保持一致。完成配置和联调前保持两个支付开关为false。

本轮线上catalog仍为旧190分商品且available=false。已根据用户提供的部署说明，在 `/opt/model_server/rent-room/private.env` 配置OfferID、现网AppKey和新生成的回调Token/AESKey，保留原AppSecret与Token Secret；文件权限0600。原配置和SQLite在线备份位于 `/opt/model_server/rent-room/backups/virtual-payment-config-20261016T043212Z`。只重建寻居独立容器加载配置，继续使用旧镜像 `rent-room-api:f186bee17c59`，健康检查通过，其他容器身份/镜像/启动时间未变。新业务代码尚未部署；微信后台配置和真实付款仍未完成。不得将客户端与服务端分开上线造成商品不一致。部署时仅更新rent-room-api；备份独立SQLite卷（使用SQLite备份接口或停止本服务后备份），保留现有环境文件及镜像以便回退，不重建其他服务。回调验签与URL检查可在关闭新购时完成，配置完成后只开放已联调的平台。

验收顺序：关闭支付时真实wx.login成功；GET回调校验；安卓1.99元真单及后台订单一致；重复通知不重复加包；模拟通知遗漏后后台主动补发；退出/换机同微信账号恢复权益；成功全额退款回收10套、失败退款保留、重复退款不重复扣；新增/导入/归档恢复拦截，归档和删除释放有效占用。另核对退款单查询回包及iOS资格，未确认前保持iOS关闭。

### 本轮定向测试与现场检查

执行 `PYTHONPATH=business_api /private/tmp/rent-room-payment-python/bin/python -m pytest -q business_api/tests/test_rent_room_capacity.py`。该文件覆盖本次全部API、SQLite迁移、固定商品、后台补发、退款结果/金额/重复通知/环境与签名边界；未运行其他业务全套测试。日志位于本worktree的 `artifacts/`。

修改前回归：漏通知后同账号登录返回limit2（预期12）；未确认付款的发货通知返回200（预期503）；显式非现网退款被接受并回收容量（预期拒绝）。原始失败分别保存为 `payment-regressions-before.log` 和 `refund-environment-before.log`。

服务端配置自检：GET签名URL校验通过，AES未知事件探针通过，错误签名返回403；微信access_token可取得。对随机不存在订单的真实签名查询返回268490002，错误签名对照返回268490003，仅证明只读接口可达及签名检查可区分，不代表发生支付。所有查询均不创建订单或修改购买权益；密钥、OpenID和token不进入报告。

尚未完成：微信后台回调保存、真实微信身份重登、1.99元实单、退款实单以及iOS资格。新代码保持草稿，不将mock和端点自检当成正式收费验收。

### 官方协议原文复核与退款兜底

2026-10-16通过服务器读取[微信查单原文](https://developers.weixin.qq.com/miniprogram/dev/server/API/VirtualPayment/api_query_order)及[通知字段](https://developers.weixin.qq.com/miniprogram/dev/platform-capabilities/business-capabilities/virtual-payment.html)，取得比旧维护者说明更明确的退款阶段：5为商户扣款完成，8为用户收款完成；支付单left_fee为退款后剩余金额。请求env=0与响应env_type=1均指生产，不能混用编码。原文保存在本机 `/private/tmp/wechat-virtual-query-order.html` 及 `/private/tmp/wechat-virtual-payment-official.json`，不提交完整网页。

据此补上漏退款通知时的原支付单全额回收，已知平台支付ID不允许被查询结果替换。发货通知必须具有匹配OpenId及生产Env；退款字段表没有Env，因此缺失不默认成沙箱或现网，靠生产支付查询和严格OpenId/WxOrderId关联，显式非生产Env仍拒绝。新增覆盖商户扣款未完成到用户收款、部分/缺失/字符串/布尔剩余金额、环境和金额不匹配、重复全额回收、迟到通知及支付结果。平台支付ID变更回归在修复前返回200（预期503），失败证据在 `artifacts/platform-identity-before.log`。

### 首笔 iOS 实单的发货中状态修复

首笔199分iOS实单的权威查单返回 `order_type=7,status=3,paid_fee=199,order_fee=199,env_type=1`，旧实现将状态3映射为pending，导致容量仍为2。当前[官方枚举](https://developers.weixin.qq.com/miniprogram/dev/server/API/VirtualPayment/api_query_order)明确状态3为“订单发货中”。状态2、3、4均在核对原金额、支付单号、订单类型和生产环境后幂等授予容量；状态3继续完成发货确认，安全通知路径以加密成功应答确认。主动查询和后台补查使用[通知已发货完成接口](https://developers.weixin.qq.com/miniprogram/dev/server/API/VirtualPayment/api_notify_provide_goods)补偿丢失或失败的通知。金额/环境/平台单号不合规则仍拒绝，退款终态仍不可恢复。此修复仅在后端，不需要更换已生成的小程序预览码。

新增状态3普通/iOS查单、重复加包保护、加密通知重复应答、金额/环境/单号异常及后台补发回归；修改前定向检查9失败、1通过，失败原因为pending未发容量、通知503和未做状态3金额核验，保留 `artifacts/ios-delivery-in-progress-before.log`。修复后容量相关67项通过，日志为 `artifacts/ios-delivery-in-progress-after.log`。

### 已到账订单查询失败的恢复

用户确认容量已为12，但同一原订单通过真实微信会话连续两次查询返回503。原服务没有记录上游具体错误码，不能据此确定原始错误码。微信接口返回40001、40014或42001时，现在使被拒绝的缓存access_token失效，获取新值后最多重试一次；并发请求共享刷新结果，业务错误不刷新令牌，也不无限重试。日志仅记录接口路径、错误码或异常类型，不记录令牌、签名、请求体和身份。维护时优先使用实际登录会话查询；另建provider获取access_token可能使运行服务缓存的旧值失效。

令牌恢复回归在修改前5失败、1通过，修复后容量相关73项通过，分别见 `artifacts/token-recovery-before.log` 和 `artifacts/token-recovery-after.log`。此变更保留原订单和已确认权益，不手动增加容量或创建补偿购买。

### 合并验收范围（2026-10-16）

用户已在iPhone确认首笔¥1.99购买到账显示1/12、错误提示消失，退出重新登录后仍为1/12。部署6fb4abe后，真实微信会话连续两次原订单查询均为HTTP200、paid、1包、总容量12；应用auth服务退出重登也恢复12，未创建新订单或调用支付。

用户明确授权验证后合并前后端PR，并暂缓退款及容量回收的实单测试。**退款回收实单未验收**，自动化退款用例不替代实单。换机和Android实单同样未验收；合入代码不代表新增部署、上传正式版或平台审核发布。

## 小搭反馈（2026-10-23）

`POST /api/rent-room/feedback` 支持未登录用户，字段为 `requestId`（16–64 位字母、数字、下划线或连字符）、`ease`、`checklist`、`functionality`、`message`（最多 2000 字）。前三项分别限定为方便/一般/不方便、合理/一般/不合理、目前正常/遇到问题；至少填写一项。多余字段拒绝，不附带房源或微信身份。

反馈写入同一持久卷的 `rr_feedback` 表；201 与匹配的 `receipt` 才代表已保存。同请求号和内容幂等，内容冲突返回409。来源地址五分钟最多20次提交；此内存限流依赖现有可信反代追加的最后一跳地址，与登录接口使用相同边界。

验证：`business_api/tests/test_rent_room_capacity.py` 和 `business_api/tests/test_rent_room_feedback.py` 共77项通过，覆盖新旧协议、1→11→21容量、数据库重开读回、重复/冲突提交、空白/非法/超长内容和限流。未执行生产部署、真实付款或反馈在线提交。


## 服务端可配置免费套数（2026-10-24）

新增 `RENT_ROOM_FREE_CAPACITY`，默认 `1`，允许非负整数（上限为 JavaScript 安全整数）。设置为 `0` 可暂停新的免费名额。配置在进程启动时读取，调整环境后只重建独立 `rent-room-api`；本 PR 不执行部署。仓库 Compose 已透传该变量；生产独立 `/opt/model_server/rent-room/docker-compose.yml` 使用的私有环境文件也需包含它，不能整体覆盖现有私有配置或重建其他服务。

| `X-Rent-Room-Capacity-Version` | 免费套数 | 元数据 |
| --- | --- | --- |
| 缺失或未知值 | 2 | 不新增字段，保持旧版严格校验 |
| `1` | 1 | 不新增字段，保持 v1 预览版 |
| `2` | `RENT_ROOM_FREE_CAPACITY` | `capacity: {version: 2, freeLimit: N}` |

v2 的公开 `GET /catalog` 即使登录和支付关闭也返回免费规则；`/session`、`/entitlements`、下单和查单统一返回规则及 `limit = freeLimit + 10 × packs`。已购包依然来自同一个已确认订单账本，不复制权益、不修改历史订单、不根据客户端声明授予免费或付费包。

新版客户端缓存最后成功规则以支持离线，首次无缓存使用 1 套；收到无元数据的旧后端响应时允许历史总容量而保留本地规则。配置调低仅限制本机新增/恢复/导入净增长，已有超额房源仍可编辑；服务端没有房源数据，不能靠调整配置删除已有记录。应先部署兼容后端再发布客户端，旧版继续返回历史免费套数。

验证：`test_rent_room_capacity_policy.py` 修改前 8 项按业务断言失败，修复后新增用例及原容量/反馈接口共 85 项通过。覆盖免费 0/1/4/20、三版协议、配置6套且关闭登录/支付、下单/到账与旧版权益、非法配置。首轮原后台补发用例一次超时，单独诊断的两个参数及最终定向运行通过；保留首轮记录，不宣称该超时已定位。Mock 不证明真实微信登录、付款或生产配置生效。证据在本 worktree `artifacts/capacity-policy/`。
