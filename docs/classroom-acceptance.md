# 教室定时锁定验收：换设备后哪一次锁屏才算演示合格

日期场景：2026-12-04（课表按 30 分钟一“格”，第 1 格 08:00 起）。
实现：`classroom.py`（标准库 + 与恢复柜台同一个 `data/desk.db`），入口 `./classroom`
或 `./desk classroom ...`；测试 `tests/test_classroom.py`（13 个测试全绿）。

## 一句话结论

**账号上的 `auto_lock_minutes` 数字改了，不等于教室锁屏。** 演示合格只认一条链：
配置岗从**已提交的真实修订** → **其归属且当时可用的接管单** → **开单时冻结的两份证据状态**
签发**指明设备与生效区间的配置凭单** → 控制台把凭单载入**实装计时器（模拟）** →
计时器在两格窗口内**真的触发 `screen_locked`** → 发出带哈希的**合规回执** → 验收 `accepted`。

本次按任务允许的“任选一项”，正式执行的是**第一项：与目标室同参数的联调板提前验证（board 路径）**。
在该路径下，答案是：

> **`C-DEMO-1204` 演示课在目标教室 `room-demo-301` 第 7 格开课（11:00）后的首次真实锁屏
> `lk-demo-room-first`，时间 `2026-12-04T11:05:00`（Alice 真实修订 `auto_lock_minutes 30→5`），
> 回执 `rcp-demo-room-compliance`，验收 `acc-demo-qualified=accepted`。**

联调板第 5 格的 `lk-demo-board-first`（10:05）只证明“同参数定时器真能触发、凭据未改即从首格启用”，
它发生在联调板 `room-board-link` 上，**不是目标教室演示的合格锁屏**。

备选的第二项（目标室实机验证）也已完整实现并持久化在分支库
`data/classroom/real-machine-path.db`：该路径下合格判定锁屏是第 7 格实机验证的
`lk-demo-real-first`（11:05，回执 `rcp-demo-real-verify`，验收 `acc-demo-real-verified=verified`），
合格后正式演示按规则改到第 9 格，其自身锁屏为 `lk-demo-formal-first`（12:05）。

## 调度冲突的处置（board 路径，主库 data/desk.db）

| 资源 | 约束 | 处置 |
|---|---|---|
| 联调板 `room-board-link` | 第 5、6 格是唯一连续空档；两种联调都要连续两格；听力课 `C-LISTEN-1204` 已买下这两格 | 第 5–6 格用于演示配置的两格联调（10:00–11:00） |
| 听力课 `C-LISTEN-1204` | 原合同 `contract-listen-0506` 约定征用第 5/6 格时按原合同改期 | 依合同改期到同板第 11–12 格（13:00–14:00），记录 `sch-listen-resched-1112` |
| 目标教室 `room-demo-301` | 实机到第 7 格（11:00）才归还；演示课第 7 格开始 | 演示保留第 7–8 格（11:00–12:00），联调合格后直接开演 |

两个课号下的**实际开场**与**首次锁屏**（完整机器可读输出见
`data/classroom/course-lock-records.txt`）：

| 课号 | 场次 | 实际开场 | 首次锁屏 | 回执 / 验收 |
|---|---|---|---|---|
| `C-DEMO-1204` | 联调板集成验证 `ses-demo-board-check`（格 5–6，`room-board-link`） | 10:00 | `lk-demo-board-first` **10:05**（+5min） | `rcp-demo-board-integration` / `acc-demo-board-verified=verified` |
| `C-DEMO-1204` | **目标室正式演示** `ses-demo-room-class`（格 7–8，`room-demo-301`） | **11:00** | **`lk-demo-room-first` 11:05（合格）** | `rcp-demo-room-compliance` / **`acc-demo-qualified=accepted`** |
| `C-LISTEN-1204` | 听力课改期场 `ses-listen-resched`（格 11–12，`room-board-link`） | 13:00 | `lk-listen-first` **13:07**（Carol 修订 7 分钟） | `rcp-listen-1112` / `acc-listen-accepted=accepted` |

演示凭单链（两份凭单同一凭据指纹 `9028a11dfcb1…`，证明凭据未更改）：

```
setting_revisions #1 acct-alice 30->5 @2026-11-26T20:22  (dev-alice-new)
  └─ order ord-alice-1  state=active  accepted 20:18
       └─ order_evidence 恰好两行：cnf-alice-paper(src-alice-paper)
                              + cnf-alice-witness(src-alice-witness)  （开单时冻结）
  └─ cr_config_credentials cfgcred-alice-lock5  fingerprint=sha256(修订+单+冻结证据)
       ├─ cr_vouchers vch-demo-board-0506  设备 dev-alice-new  区间 10:00–11:00（格5-6，联调板）
       │     └─ load load-vch-demo-board-0506 @10:00 enable_from_first_slot=1
       │           └─ screen_locked 10:05 -> rcp-demo-board-integration -> verified
       └─ cr_vouchers vch-demo-room-0708   设备 dev-alice-new  区间 11:00–12:00（格7-8，目标室）
             └─ load load-vch-demo-room-0708 @11:00 fingerprint_match=1（与联调同指纹）
                   └─ screen_locked 11:05 lk-demo-room-first
                         -> rcp-demo-room-compliance (payload hash e84dcdb4…)
                         -> acc-demo-qualified=accepted  ← 演示合格
```

## 暂停旧单不能开新时段（Bob 反例）

`acct-bob` 的真实修订 #2（30→5，`ord-bob-1`，20:22）本身已提交；但 21:10 见证来源被改成
纸册的同步副本后，柜台把 `ord-bob-1` 重新校验为 `paused`（审计 `order.validate`
`NOT_INDEPENDENT`，`order_paused_at=2026-11-26T21:10:00`）。

配置岗 2026-12-04 09:00 尝试凭该旧单为目标室第 9–10 格（12:00 起，远在暂停之后）开新时段，
凭单 `vch-bob-oldorder-denied` 被拒：

```
deny_code = ORDER_PAUSED_NEW_INTERVAL
reason    = 接管单 ord-bob-1 已于 2026-11-26T21:10 暂停；生效区间自 2026-12-04T12:00
            （第 9 格起）属于暂停后的新时段，不得凭旧单开课；须重新到场立新单与新修订
```

该凭单 `status=denied`，**没有** `cr_timer_loads`、没有会话、没有锁屏。

## 新增无人争板教室：同一账号/课号下的三段处置

新增教室 `room-west-202`（西配楼 202，无人争板）、新增虚构账号
**`acct-lin-zhou`（林舟）** 与新课号 **`C-WEST-1204`**。该账号有完整独立接管：
`ord-lin-west`（纸册 + 教务见证席两份独立证据，2026-12-02 签收），真实修订
`setting_revisions #5：30→8`（`dev-lin-new`，09:05）；同时旧机 `dev-lin-old` 上留有
未确认草稿 `chg-lin-same-draft`，提议值**恰好也是 8**（同值草稿）。

| 段 | 来源 / 现场计时器 | 配置岗与控制台行为 | 记录结果 |
|---|---|---|---|
| ① 正常验收 | 真实修订 #5（8 分钟）+ 可履约型号 `tm-console-a1`；格 2–3（08:30–09:30） | 凭单 `vch-west-ok-0203` 签发并载入；08:30 武装，**08:38 实际锁屏** `lk-west-ok-first` | 回执 `rcp-west-ok`（hash `51075b6e…`）；`acc-west-accepted=accepted` ✅ |
| ② 只改来源为旧机同值草稿 | `draft:chg-lin-same-draft`（pending，proposed=8） | 配置岗拒绝签发：`vch-west-draft-denied` `DRAFT_NOT_COMMITTED_REVISION`；**不给控制台凭单**，无载入/无会话/无锁屏 | `acc-west-draft-blocked=blocked_no_voucher` |
| ③ 换回真修订、只换无法履约的计时器 | 真实修订 #5 + 现场计时器改为旧型 `tm-legacy-l30`（仅固定 30 分钟、无定时触发）；格 13–14（14:00–15:00） | 凭单 `vch-west-badtimer-1314` 合法签发并载入（`capability_ok=0`）；模拟计时器在两格内**没有** `screen_locked`，只有 `timer_capability_failed` | **`acc-west-owed=pending_verification`（欠验）**，无回执；教室最终保留 L30 型号待换可履约型号复验 |

第 ②③ 段合起来说明题眼：**账号里的数字一直是 8**（`settings` 与真实修订一致），
但第 ② 段根本没有有效凭单、第 ③ 段计时器无法履约——数字相同不等于教室锁屏、更不等于验收合格。

可分别查询该账号/课号的配置与锁屏动作：

```bash
./classroom vouchers --course C-WEST-1204     # 配置凭单（含两条 denied）
./classroom locks    --course C-WEST-1204     # 锁屏/能力失败事件
./classroom courses  C-WEST-1204             # 开场/首锁/回执/验收全链
./classroom owed                              # 欠验与阻断记录
```

## 备选路径（real）分支库

`data/classroom/real-machine-path.db` 是主库 board 台账的分叉副本，跑 `--choice real`
后只重建教室表（恢复柜台数据不动），按题设另一规则落账：

- 听力课 `C-LISTEN-1204` 不被占用联调板：格 5 第 10:00 真开课（`ses-listen-0506`），
  首次锁屏 `lk-listen-first` 10:07，回执 `rcp-listen-0506`，验收 accepted；
- 目标室第 7–8 格从开课开始实机验证：11:00 开场，`lk-demo-real-first` 11:05，
  回执 `rcp-demo-real-verify`，`acc-demo-real-verified=verified`（合格）；
- 合格后正式演示改到第 9–10 格：12:00 开场，`lk-demo-formal-first` 12:05，
  回执 `rcp-demo-formal`，`acc-demo-formal-qualified=accepted`；
- Bob 旧单拦截、Lin 新教室三段处置在分支中同样存在且一致。

报告文本：`data/classroom/report-board-main.txt`、`data/classroom/report-real-branch.txt`。

## 复查命令

```bash
./classroom verify                 # 恢复柜台 + 教室台账一致性（回执哈希、凭单-载入-会话闭环）
./classroom report                 # 主库完整报告
./classroom courses C-DEMO-1204   # 演示课：两次开场 + 两次锁屏（板验证 / 目标室合格）
./classroom courses C-LISTEN-1204 # 听力课：改期后实际开场与首次锁屏
./classroom locks                  # 全部锁屏事件时间线
./classroom receipts               # 全部合规回执
./classroom owed                   # 欠验/阻断记录
./desk classroom courses C-WEST-1204   # 等价透传入口
python3 -m unittest discover -s tests -v   # 13 个测试
```

重建：`./desk demo` 会重建恢复柜台并自动以 board 路径生成教室台账；
单独重建教室台账：`./classroom run --choice board`（只清 `cr_*` 表，不动恢复数据，可重复执行）；
备选路径：`./classroom --db data/classroom/real-machine-path.db run --choice real`。

## 判定规则（程序强制）

1. 凭单来源只接受 `setting_revisions` 中真实提交的修订；`pending_changes` 草稿一律
   `DRAFT_NOT_COMMITTED_REVISION` 拒绝，同值也不行。
2. 凭单在生效区间起点重新校验归属接管单：`paused` 且区间不早于暂停时刻 →
   `ORDER_PAUSED_NEW_INTERVAL`；证据失效/血缘不独立 → 柜台既有错误码。
3. 修订值必须满足教室 `max_lock_minutes`（场地最低保护，本场景三教室均为 10 分钟），
   否则 `VENUE_PROTECTION_UNMET`。
4. 载入时校验计时器型号能力（`scheduled_trigger` 与支持分钟档）；跨场次复用凭据时比对
   指纹，不一致报 `CREDENTIAL_CHANGED`，不得按“凭据未更改”从首格启用。
5. 模拟计时器按分钟推进；只有窗口内出现 `screen_locked` 才生成哈希回执与
   `accepted/verified` 验收；否则写 `pending_verification` 欠验且无回执。
6. `classroom verify` 校验：合格验收必有回执且回执哈希可重算、首锁事件存在；
   欠验/阻断不得有回执；issued 凭单必须有载入与会话；denied 凭单不得被载入；
   演示课跨格凭单指纹唯一。
