---- MODULE SubtaskLifecycle ----
(*
 * SubtaskLifecycle: 跨进程子任务生命周期 x 父账本幂等记账 x 终态可达。
 *
 * 建模依据（仓库内真实实现，未做平台固化）：
 *   - oi_core/tasks/protocol.py
 *       SubtaskGrant 是父侧交给子侧的契约（contract_version/child_id/
 *       parent_id/depth/limits）；SubtaskReceipt.__post_init__ 要求 outcome
 *       必须属于 CANONICAL_OUTCOMES，否则构造失败（"outcome must be a
 *       canonical outcome"）；outcome_for_run_status 把内核 run status
 *       映射为规范 outcome，未知 status 回退 failed（新状态不能冒充成功）。
 *   - oi_core/tasks/kernel.py
 *       reserve_child/create_child 派生受限子预算并登记子任务，对应 grant；
 *       _record 对同一 child_id 的第二次终态记录直接拒绝
 *       （"child outcome was already recorded"），终态只登记一次。
 *   - harness/src/adapters/ctf/ctf_router/supervisor.py
 *       _validated_receipt 校验 receipt 的 child_id/domain/domain_status，
 *       不匹配即丢弃（worker_receipt_rejected）；
 *       _usage_counters 以 receipt 已观测的计数为准，None 逐项回退旧字段，
 *       父侧双读同一 report 不会把两个来源相加；
 *       _record_worker_usage 用稳定 usage_id = "report:{run_id}:{seq}"
 *       记账，同一 report 只入账一次。
 *   - harness/src/adapters/ctf/ctf_router/board.py
 *       record_usage 按 usage_id 去重（_usage_seen）：重复 id 返回当前
 *       预算行，不重复累加。
 *
 * 建模口径：
 *   - 账本按 run_id 去重（契约层口径：同一 run 的 receipt 只入账一次）。
 *     实现中 usage_id 由 run_id 与报告序号拼成；父侧重复读到同一 report 时
 *     该 id 不变，board 去重保证账本不重复。
 *   - usage 数值抽象为常数 USAGE_UNIT：本模型只关心记账的次数与幂等性，
 *     不关心计数值、预算与并发竞争。
 *   - outcome 与生命周期状态是两个维度。outcome 属于回执，随回执写入账本；
 *     failed/cancelled/timed_out 作为生命周期终态表示未进入
 *     receipt -> ledger 链的结束（子进程崩溃、父取消、deadline），此时
 *     账本不变。带回执的失败走 receipted -> recorded -> closed，
 *     outcome=failed 正常入账。
 *   - trail 是辅助变量，记录每个 run 的状态轨迹，只用于把「终态无出边」
 *     「关闭后不再受理」这类转换性质表达为可检验的状态不变量；
 *     它不改变系统行为。
 *
 * 核心命题：
 *   P1 账本对每个 run_id 至多一条记录，重复送达 receipt 不改变账本。
 *   P2 已关闭的 run 不再接受 receipt。
 *   P3 入账 outcome 只能来自 CANONICAL_OUTCOMES。
 *   P4 终态无出边。
 *   P5 所有非终态在弱公平下可达某终态。
 *
 * 覆盖范围：生命周期状态机、回执 outcome 校验、父账本幂等、终态可达。
 * 不覆盖：网络分区、父/子进程崩溃与重启、消息乱序或丢失、真实计时与
 * 性能，以及平台提交语义（提交回执由模型外部的平台交互负责）。
 *)
EXTENDS Naturals, Sequences

(* 并发子任务集合。父账本按 run_id 去重，故需要多个 run 才能观察跨 run 的
   记账隔离与「每个 run 至多一条」的全局形态。 *)
CONSTANT RunIds

(* protocol.py: CANONICAL_OUTCOMES *)
CANONICAL_OUTCOMES ==
    {"completed", "failed", "timed_out", "cancelled", "killed",
     "blocked", "needs_reconciliation"}

(* outcome 输入字母表：规范集合，加上一个非规范占位（任意字符串输入的抽象）。 *)
OutcomeInputs == CANONICAL_OUTCOMES \cup {"garbage"}

(* 非规范输入：必须被拒绝，不进入状态机。 *)
BogusOutcomes == OutcomeInputs \ CANONICAL_OUTCOMES

(* usage 只建模「记一次」：数值本身不承载模型要验证的性质。 *)
USAGE_UNIT == 1

(* 主链上的非终态；receipted 表示 receipt 已通过校验并被接受。 *)
NonTerminalStatuses ==
    {"created", "granted", "running", "receipted", "recorded"}

(* 终态：closed 是正常收口；failed/cancelled/timed_out 是无回执结束。 *)
TerminalStatuses ==
    {"closed", "failed", "cancelled", "timed_out"}

Statuses == NonTerminalStatuses \cup TerminalStatuses

(* 已写 receipt 的生命周期状态：receipt 接受后到关闭前。 *)
ReceiptWrittenStatuses == {"receipted", "recorded", "closed"}

(* 账本条目。usage 恒为 USAGE_UNIT；outcome 来自回执且必须是规范值。
   账本用写入序列（日志）表示，而不是集合：集合对相同元素自动去重，会
   掩盖「重复 receipt 又写了一次」这类错误；序列把每次写入都保留为可检验
   的对象。不变量 P1 成立时该序列与 run_id -> usage 的映射一一对应。 *)
LedgerEntry ==
    [run : RunIds, outcome : CANONICAL_OUTCOMES, usage : {USAGE_UNIT}]

(* 状态机的合法迁移。created 直接到 failed/cancelled 表示派发阶段即失败
   （spawn 失败或父取消）；timed_out 只能发生在 running（deadline 到期）。 *)
LegalEdges ==
    { <<"created", "granted">>,
      <<"granted", "running">>,
      <<"running", "receipted">>,
      <<"receipted", "recorded">>,
      <<"recorded", "closed">>,
      <<"created", "failed">>,
      <<"granted", "failed">>,
      <<"running", "failed">>,
      <<"created", "cancelled">>,
      <<"granted", "cancelled">>,
      <<"running", "cancelled">>,
      <<"running", "timed_out">> }

VARIABLES
    status,          (* RunIds -> 生命周期状态 *)
    trail,           (* RunIds -> 状态轨迹（辅助变量，仅用于不变量检查） *)
    receiptOutcome,  (* RunIds -> 已接受回执的 outcome；"none" 表示尚无回执 *)
    garbageSeen,     (* 非规范 outcome 被拒绝过的 run 集合 *)
    ledger,          (* 账本写入日志（一条一次记账）：每 run 至多一条由 P1 保证 *)
    replayed         (* receipt 被重复送达（父侧双读/replay）的 run 集合 *)

vars == <<status, trail, receiptOutcome, garbageSeen, ledger, replayed>>

(* 一次合法迁移：推进状态并追加轨迹。只被下面的动作调用。 *)
Advance(r, s) ==
    /\ status' = [status EXCEPT ![r] = s]
    /\ trail' = [trail EXCEPT ![r] = Append(@, s)]

Init ==
    (* 初始：所有子任务已声明但尚未派发（created）。 *)
    /\ status = [r \in RunIds |-> "created"]
    /\ trail = [r \in RunIds |-> <<"created">>]
    /\ receiptOutcome = [r \in RunIds |-> "none"]
    /\ garbageSeen = {}
    /\ ledger = <<>>
    /\ replayed = {}

(* created -> granted：父侧下发 SubtaskGrant（契约版本、child_id、limits）。 *)
Grant(r) ==
    /\ status[r] = "created"
    /\ Advance(r, "granted")
    /\ UNCHANGED <<receiptOutcome, garbageSeen, ledger, replayed>>

(* granted -> running：子任务开始执行。 *)
StartRun(r) ==
    /\ status[r] = "granted"
    /\ Advance(r, "running")
    /\ UNCHANGED <<receiptOutcome, garbageSeen, ledger, replayed>>

(*
 * running -> receipted：回执通过 _validated_receipt 的校验并被接受。
 * 只有规范 outcome 能进入该迁移（对应 SubtaskReceipt.__post_init__ 的拒绝）。
 *)
AcceptReceipt(r, o) ==
    /\ status[r] = "running"
    /\ o \in CANONICAL_OUTCOMES
    /\ receiptOutcome' = [receiptOutcome EXCEPT ![r] = o]
    /\ Advance(r, "receipted")
    /\ UNCHANGED <<garbageSeen, ledger, replayed>>

(*
 * 非规范 outcome 的回执被拒绝：状态与账本不变，只记录拒绝事实。
 * 对应 from_dict/__post_init__ 抛错后 supervisor 丢弃该 receipt。
 *)
RejectReceipt(r, o) ==
    /\ status[r] = "running"
    /\ o \in BogusOutcomes
    /\ garbageSeen' = garbageSeen \cup {r}
    /\ UNCHANGED <<status, trail, receiptOutcome, ledger, replayed>>

(*
 * 账本写入的幂等实现：run_id 已在账本中则不改变账本。
 * Record 与 ReplayReceipt 共用这一条写入路径，重复 receipt 因此不会
 * 产生第二条记录（对应 board.record_usage 按 usage_id 去重）。
 *)
LedgerAfterWrite(led, r, o) ==
    IF \E i \in 1..Len(led) : led[i].run = r
    THEN led
    ELSE Append(led, [run |-> r, outcome |-> o, usage |-> USAGE_UNIT])

(* receipted -> recorded：把已接受回执的 outcome 与 usage 记入父账本。 *)
Record(r) ==
    /\ status[r] = "receipted"
    /\ ledger' = LedgerAfterWrite(ledger, r, receiptOutcome[r])
    /\ Advance(r, "recorded")
    /\ UNCHANGED <<receiptOutcome, garbageSeen, replayed>>

(*
 * 重复送达：recorded/closed 的 run 再次收到同一 receipt（父侧双读或重放）。
 * 走同一条幂等写入路径；只增加 replayed 标记，不改变状态与账本。
 *)
ReplayReceipt(r) ==
    /\ status[r] \in {"recorded", "closed"}
    /\ ledger' = LedgerAfterWrite(ledger, r, receiptOutcome[r])
    /\ replayed' = replayed \cup {r}
    /\ UNCHANGED <<status, trail, receiptOutcome, garbageSeen>>

(* recorded -> closed：父侧完成收口，该 run 不再接受新的回执。 *)
Close(r) ==
    /\ status[r] = "recorded"
    /\ Advance(r, "closed")
    /\ UNCHANGED <<receiptOutcome, garbageSeen, ledger, replayed>>

(* 无回执结束：派发失败或子进程崩溃。终态，账本不变。 *)
Fail(r) ==
    /\ status[r] \in {"created", "granted", "running"}
    /\ Advance(r, "failed")
    /\ UNCHANGED <<receiptOutcome, garbageSeen, ledger, replayed>>

(* 无回执结束：父侧取消。终态，账本不变。 *)
Cancel(r) ==
    /\ status[r] \in {"created", "granted", "running"}
    /\ Advance(r, "cancelled")
    /\ UNCHANGED <<receiptOutcome, garbageSeen, ledger, replayed>>

(* 无回执结束：deadline 到期（对应 RunStatus deadline_exceeded -> timed_out
   的无回执分支）。终态，账本不变。 *)
Timeout(r) ==
    /\ status[r] = "running"
    /\ Advance(r, "timed_out")
    /\ UNCHANGED <<receiptOutcome, garbageSeen, ledger, replayed>>

Next ==
    \/ \E r \in RunIds : Grant(r)
    \/ \E r \in RunIds : StartRun(r)
    \/ \E r \in RunIds : \E o \in CANONICAL_OUTCOMES : AcceptReceipt(r, o)
    \/ \E r \in RunIds : \E o \in BogusOutcomes : RejectReceipt(r, o)
    \/ \E r \in RunIds : Record(r)
    \/ \E r \in RunIds : ReplayReceipt(r)
    \/ \E r \in RunIds : Close(r)
    \/ \E r \in RunIds : Fail(r)
    \/ \E r \in RunIds : Cancel(r)
    \/ \E r \in RunIds : Timeout(r)

Spec == Init /\ [][Next]_vars

(*
 * 推进动作：任一非终态至少有一个推进动作可用；每个推进动作都严格增加
 * 轨迹长度，故单个 run 至多推进 5 步。
 *)
Progress(r) ==
    \/ Grant(r)
    \/ StartRun(r)
    \/ \E o \in CANONICAL_OUTCOMES : AcceptReceipt(r, o)
    \/ Record(r)
    \/ Close(r)
    \/ Fail(r)
    \/ Cancel(r)
    \/ Timeout(r)

(* 弱公平：每个 run 的推进机会不能被无限推迟。 *)
Fairness == \A r \in RunIds : WF_vars(Progress(r))

FairSpec == Spec /\ Fairness

(*
 * 不变量 1（P1）：账本中每个 run_id 至多一条记录。
 * 等价于写入日志在 run_id 上无重复，可视为 run_id 上的函数。
 *)
InvLedgerUnique ==
    \A i, j \in 1..Len(ledger) :
        ledger[i].run = ledger[j].run => i = j

(* 账本的映射视图：未入账时为 0。P1 成立时 CHOOSE 取到唯一一条。 *)
LedgerEntryFor(r) ==
    CHOOSE i \in 1..Len(ledger) : ledger[i].run = r

LedgerUsage(r) ==
    IF \E i \in 1..Len(ledger) : ledger[i].run = r
    THEN (ledger[LedgerEntryFor(r)]).usage
    ELSE 0

(* 账本条目形状：run 在 RunIds 中，outcome 规范，usage 为 USAGE_UNIT。 *)
InvLedgerShape ==
    \A i \in 1..Len(ledger) : ledger[i] \in LedgerEntry

(*
 * 不变量 2（P2）：已关闭的 run 不再 accept receipt。
 * 关闭后若再受理，轨迹会在 closed 之后出现 receipted/recorded；
 * 同时 closed 状态必须已有一条完整记账。
 *)
InvClosedNoReaccept ==
    /\ \A r \in RunIds :
           \A i, j \in 1..Len(trail[r]) :
               (trail[r][i] = "closed" /\ i < j)
                   => trail[r][j] \notin {"receipted", "recorded"}
    /\ \A r \in RunIds :
           status[r] = "closed" => LedgerUsage(r) = USAGE_UNIT

(*
 * 不变量 3（P3）：已接受的回执与已入账的 outcome 都必须来自
 * CANONICAL_OUTCOMES。非规范输入只会进入 RejectReceipt 分支。
 *)
InvOutcomeCanonical ==
    /\ \A r \in RunIds :
           status[r] \in ReceiptWrittenStatuses
               => receiptOutcome[r] \in CANONICAL_OUTCOMES
    /\ \A i \in 1..Len(ledger) : ledger[i].outcome \in CANONICAL_OUTCOMES

(*
 * 不变量 4（P4）：终态无出边。
 * 轨迹中任何终态都只能是最后一个元素；它由所有动作的守卫共同保证，
 * 这里对可达状态直接检验。
 *)
InvTerminalNoOutEdge ==
    \A r \in RunIds :
        \A i \in 1..(Len(trail[r]) - 1) :
            trail[r][i] \notin TerminalStatuses

(* 当前状态必须落在声明过的状态集合中。 *)
InvStatusAllowed ==
    \A r \in RunIds : status[r] \in Statuses

(* 轨迹与当前状态一致：status 是轨迹的最后一个元素。 *)
InvStatusTrailConsistent ==
    \A r \in RunIds : status[r] = trail[r][Len(trail[r])]

(* 轨迹中每一步都是 LegalEdges 中的合法边。 *)
InvTrailLegal ==
    \A r \in RunIds :
        \A i \in 1..(Len(trail[r]) - 1) :
            <<trail[r][i], trail[r][i + 1]>> \in LegalEdges

(*
 * 性质：不存在「receipt 已写但账本重复」的状态。
 * recorded/closed 的 run 账本恰好一条；receipt 被重复送达后仍恰好一条，
 * 即双读既没有重复记账，也没有丢失记账。
 *)
InvReceiptBookedExactlyOnce ==
    \A r \in RunIds :
        (status[r] \in {"recorded", "closed"} \/ r \in replayed)
            => LedgerUsage(r) = USAGE_UNIT

(* 账本条目与已接受回执的 outcome 一致：入账来源可追溯。 *)
InvLedgerMatchesReceipt ==
    \A i \in 1..Len(ledger) :
        ledger[i].outcome = receiptOutcome[ledger[i].run]

(*
 * P5：所有非终态在弱公平下可达某终态。
 * 每个 run 的推进步数有限（轨迹长度上界 6），Fairness 禁止无限推迟。
 *)
PropEventuallyTerminal ==
    \A r \in RunIds :
        (status[r] \notin TerminalStatuses) ~> (status[r] \in TerminalStatuses)

====
