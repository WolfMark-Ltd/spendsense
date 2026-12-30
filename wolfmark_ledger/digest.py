"""Local digest: a readable report from existing calculations only.

Builds a Markdown usage summary for a trailing window by transmitting
figures from the analytics, economics, membership and weather builders.
No accounting happens here: numbers and statuses cross from the builders,
while all prose is digest-owned and localised below.

Model rules (each has a regression test):

1. Every figure is transmitted from a builder report, never recomputed.
   Previous-period deltas appear only when the analytics builder marks the
   comparison comparable.
2. API-equivalent value, metered spending, incremental cash and subscription
   fees are reported in separate sections and never summed. The economics
   difference keeps its "estimated value comparison" label; the report
   contains no savings or advice language.
3. Windowed usage figures (trailing days) and current-cycle membership and
   allowance information carry explicit, distinct window labels and are
   never implied to cover the same period.
4. Missing data is never a zero: unrecorded windows read unknown, genuine
   empty windows read zero, and partial windows read observed figures with
   a partial note. Unpriced usage makes values lower bounds internally.
5. Provider-reported allowance information is labelled as such; the digest
   never invents consumption, quotas or forecasts of its own.
6. The report contains no prompts, responses or credentials. Project paths
   are included when Hermes associates them with recorded usage.
7. Window coverage and incomplete-evidence counts are
   stated once in the opening coverage summary; later sections keep only
   the limitations specific to their own figures.
8. Cost-rule billing kinds can never attribute membership (the included /
   credits / free profile kinds are legacy-ignored), so metered_usd is
   reported as an all-cost-rules total. The membership-attributed figure comes
   from subscription entitlement attribution in the fees section.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from . import analytics
from . import economics
from . import membership_store as mstore
from . import store as ustore
from .pricing import Catalogue, load_catalogue
from .terminal_text import escape_controls

#: Report vocabulary and templates. Plain data, deliberately not a framework:
#: new report sentences go here in both languages or not at all.
STRINGS: dict[str, dict[str, str]] = {
    "en": {
        "title": "SpendSense digest",
        "generated": "Generated {ts} UTC",
        "period_days": "Last {days} days ({start} → {end} UTC)",
        "cycle_as_of": "Current allowance cycle, as of {date}",
        "unknown": "—",
        "heading_usage": "Usage",
        "heading_models": "Top models by priced API-equivalent subtotal",
        "heading_providers": "Providers",
        "heading_projects": "Projects",
        "project_unattributed": "Unattributed",
        "project_empty": "No projects recorded in this window.",
        "project_repository": "Repository", "project_directory": "Directory",
        "project_method": "Projects use session workspaces; missing associations remain unattributed. Shared membership fees are not assigned to projects. See Help & FAQ for details.",
        "heading_value": "Usage value (API-equivalent)",
        "heading_spending": "API expenditure and cash",
        "heading_fees": "Subscription fees",
        "heading_fees_profile": "Subscription fees · all projects",
        "heading_allowances_profile": "Current allowance status · all projects",
        "heading_coverage_profile": "Attribution and reconciliation · all projects",
        "project_filter": "Selected projects",
        "heading_allowances": "Current allowance status",
        "heading_changes": "Changes since the previous {days} days",
        "heading_coverage": "Attribution and reconciliation",
        "heading_report_coverage": "Report coverage",
        "heading_methodology": "Methodology",
        "label_window_coverage": "Window coverage",
        "coverage_complete": "Complete",
        "coverage_partial": "Partial — available history starts inside this window",
        "coverage_unobserved": "Unobserved — usage cannot be stated",

        "summary_money_estimated": "API-equivalent value prices all recorded usage at catalogue rates; API expenditure is spend a paid membership does not cover.",
        "summary_money_confirmed": "Provider-reported charges are confirmed per-call records; subscription fees are saved declarations.",
        "summary_complete": "Recording covers the full window and every recorded call is priced and classified.",
        "summary_unknown_kind": "{calls} call(s) have no matching cost rule or an unknown billing arrangement, so the extra-cash figure is incomplete; see {section} below.",

        "label_calls": "Calls",
        "label_input": "Input tokens",
        "label_output": "Output tokens",
        "label_cache_read": "Cache-read tokens",
        "label_cache_write": "Cache-write tokens",
        "label_api_value": "API-equivalent value",
        "label_pricing_coverage": "Priced tokens",
        "label_unpriced": "Unpriced tokens",
        "gateway_estimate": "Estimated ",
        "label_metered": "API expenditure",
        "label_incremental": "Extra cash (incremental) spending",
        "label_credits": "Credits consumed",
        "label_unvalued": "Unclassified calls",
        "label_unknown_arrangement": "Calls with unknown billing arrangement",
        "label_unpriced_calls": "Unpriced calls",
        "label_provider_charges": "Provider-reported charges",
        "provider_charge_coverage": "({confirmed} of {calls} recorded calls confirmed)",
        "label_fees_monthly": "Known monthly fees ({currency})",
        "label_fees_window": "Fees in window ({currency})",
        "label_usage_value": "Estimated API value attributed to memberships",
        "label_difference": "Estimated value comparison (API-equivalent minus fees)",
        "note_membership_basis": "What this usage would cost at API rates — not a bill, and not cash saved. Usage is attributed to subscriptions by route; any overage beyond included allowances is not split out.",
        "label_recording_since": "Recording since",
        "label_recording_last": "Last recorded call",
        "label_attributed": "Attributed tokens",
        "label_unattributed": "Unattributed tokens",
        "label_ambiguous": "Ambiguous tokens",
        "change_was": "(was {value})",
        "col_model": "Model",
        "col_provider": "Provider",
        "col_calls": "Calls",
        "col_tokens": "Tokens",
        "col_cost": "API-equiv",
        "col_account": "Account",
        "col_cycle_ends": "Calculated cycle end",
        "col_days_left": "Calculated days left",
        "col_status": "Status",
        "verdict_ahead": "Ahead of pace",
        "verdict_on_track": "On track",
        "verdict_behind": "Behind pace",
        "verdict_exhausted": "Exhausted",
        "verdict_unknown": "Unknown",
        "note_no_calls": "No calls recorded in this window.",
        "note_unknown": "Recording coverage for this window is incomplete, so usage cannot be stated.",
        "note_unpriced_calls": "{calls} call(s) lack complete usage or price evidence; an unpriced token count of zero does not make their value zero.",
        "note_billing_rule_missing": "{calls} call(s) have no matching billing rule; review the rules in Settings → Advanced billing rules.",
        "note_billing_evidence_missing": "A billing rule matched {calls} call(s), but API price or provider charge evidence is missing; check the price catalogue and recorded charges.",
        "note_billing_rules_unreadable": "Billing rules could not be read, so a match could not be checked for {calls} call(s); repair the rules file and retry.",
        "note_billing_reason_unknown": "{calls} call(s) are unclassified; the record does not say whether no rule matched or price/charge evidence was missing. Review both in Settings → Advanced billing rules.",
        "note_actual_not_recorded": "Actual provider charges are incomplete: some calls lack confirmed per-call records or complete recording coverage.",
        "note_unknown_fee_accounts": "{count} subscription fee(s) are unknown ({names}); the known subtotal excludes them.",
        "note_historical_fee_missing": "{count} current subscription fee(s) cannot be allocated to this window because historical fee evidence is missing ({names}); no effective date is inferred.",
        "note_no_calls_spending": "No calls were recorded in this window.",
        "note_fees_prorata": "Fees are allocated pro-rata to the reporting window.",
        "note_fx_converted": "Fees in {currency} were converted at {rate} USD per {currency}, dated {date} ({source}).",
        "note_fx_stale": "The {currency} rate above predates this reporting window; updating it would change the comparison.",
        "note_fee_zero_use_complete": "Account {label}: no usage was attributed to this account in the fully observed window, so its declared fee counts against $0 observed value{contrib}. Treat any negative difference as an estimate for this window, not a confirmed loss.",
        "note_fee_zero_use_partial": "Account {label}: no usage was attributed to this account, but recording does not cover the full window, so usage may be unrecorded rather than unused. Its declared fee is included in the fee total{contrib}; treat the comparison as conditional.",
        "note_fee_zero_use_contrib": ", contributing {amount} to the comparison",
        "note_fee_window_missing_complete": "Account {label}: no usage was attributed to this account in the fully observed window. Its {monthly} fee is known but cannot be allocated to this window because historical fee evidence is missing, so it enters neither the window fee total nor the comparison.",
        "note_fee_window_missing_partial": "Account {label}: no usage was attributed to this account, but recording does not cover the full window, so usage may be unrecorded rather than unused. Its {monthly} fee is known but cannot be allocated to this window because historical fee evidence is missing, so it enters neither the window fee total nor the comparison.",
        "note_partial_comparison": "Some inputs are partial, so treat the comparison as approximate.",
        "note_theoretical_comparison": "A paid subscription shows no observed usage while unattributed usage exists; treat the comparison as theoretical on observed usage, not a verdict on value.",
        "note_unattributed_comparison": "Unattributed or ambiguous usage exists; the comparison covers attributed usage only and stays theoretical until it is attributed.",
        "note_fx_aged_comparison": "An FX rate over 30 days old was used; treat the converted comparison as indicative, not definitive.",
        "note_unavailable_comparison": "Comparison unavailable: fees, coverage or rates are missing.",
        "note_unattributed": "Usage on routes no account claims stays unattributed.",
        "note_ambiguous": "Usage on routes claimed by more than one account is counted once and attributed to nobody.",
        "note_allowance_current": "Allowance status is current, not windowed: it reflects saved manual marks and configured cost-rule values for the present cycle, when available.",
        "note_allowance_cycle_dates": "Cycle dates are calculated from a saved membership or plan billing-cycle anchor; if none is set, the report estimates a calendar month from the 1st. These are not provider-confirmed reset times.",
        "note_allowance_provider_scope": "Reports do not include provider usage readings or query providers. Allowance status can reflect saved manual marks and locally recorded usage under configured cost rules; local usage is not provider consumption. Check Memberships for provider readings and reset times.",
        "note_allowance_no_reading": "No provider reading or manual mark is available for {count} account(s), so the allowance status is unknown. A manual mark can be saved in Memberships.",
        "note_allowance_no_cycle": "A provider usage share is saved for {count} account(s), but no usable cycle position is available, so no pacing verdict is made.",
        "note_allowance_no_cycle_position": "No usable cycle position is available for {count} account(s), so no pacing verdict is made.",
        "note_allowance_conflict": "Provider and manual allowance readings conflict for {count} account(s); neither is used for a verdict. Resolve it in Memberships by updating or clearing the manual mark.",
        "note_allowance_prepaid_unknown": "The prepaid balance is unknown for {count} account(s) because wallet top-ups are not tracked.",
        "note_allowance_unusable_limit": "The allowance limit is unavailable or unusable for {count} account(s), so no allowance verdict can be made; update the allowance in Settings → Advanced billing rules.",
        "note_allowance_no_configured": "No configured allowance window or saved reading is available for {count} account(s). Configure an allowance in Settings → Advanced billing rules.",
        "note_allowance_other_unknown": "The available evidence cannot support an allowance verdict for {count} account(s); review the saved reading and cycle details in Memberships.",
        "note_allowance_all_unknown": "No usable allowance evidence is available for any of the {count} account(s), so every status in this table is Unknown.",
        "why_allowance_no_reading": "No provider reading or manual mark",
        "why_allowance_no_cycle": "Provider share saved, but no cycle position",
        "why_allowance_no_cycle_position": "No usable cycle position",
        "why_allowance_conflict": "Provider reading conflicts with manual mark",
        "why_allowance_prepaid": "Prepaid top-ups are not tracked",
        "why_allowance_unusable_limit": "Allowance limit unavailable or unusable",
        "why_allowance_no_configured": "No configured allowance window or saved reading",
        "why_allowance_other": "Evidence cannot support a verdict",
        "fix_in_memberships": "fix in Memberships",
        "fix_in_settings": "fix in Settings → Advanced billing rules",
        "note_no_memberships": "No memberships on file.",
        "note_no_models": "No models recorded in this window.",
        "note_no_providers": "No providers recorded in this window.",
        "spending_cycle": "Current billing cycles",
        "note_cycle_excluded": "{calls} calls outside current billing cycles are excluded from spending.",
        "note_cash_unknown": "Extra cash cannot be stated without a matching cost rule.",
        "note_credits_unknown": "Credit consumption needs a matching credit rule to be stated.",
        "note_partial_pricing": "Value comparison needs full pricing in both windows.",
        "note_previous_no_calls": "No calls were recorded in the previous window, so percentage changes are unavailable.",
        "note_previous_insufficient": "Not enough earlier history to compare yet. Recording must cover the previous window before changes can be compared.",
        "note_previous_unavailable": "The previous-window comparison is unavailable.",
        "note_recon_gap": "Recording missed about {tokens} since it began; figures may understate usage.",
        "method_local": "This report is generated locally from your recorded calls and membership store. Nothing leaves your profile unless you export it.",
        "method_windows": "Usage sections cover the trailing window above; allowance status reflects saved manual marks and current-cycle values calculated under configured cost rules when available. Cycle dates are calculated from membership or plan settings (defaulting to day 1 when unset), not provider-confirmed reset times.",
        "method_value": "API-equivalent value prices recorded tokens at current catalogue rates. It is not what you paid and not what you would pay elsewhere.",
        "method_missing": "A dash means unknown or unavailable, never zero. Zeros appear only where recording genuinely observed nothing.",
    },
    "zh": {
        "title": "SpendSense 摘要",
        "generated": "生成于 {ts} UTC",
        "period_days": "过去 {days} 天（{start} → {end} UTC）",
        "cycle_as_of": "当前额度周期（截至 {date}）",
        "unknown": "—",
        "heading_usage": "用量",
        "heading_models": "按已定价 API 等值小计排名的模型",
        "heading_providers": "服务商",
        "heading_projects": "项目",
        "project_unattributed": "未归属",
        "project_empty": "此时间段没有记录项目。",
        "project_repository": "代码库", "project_directory": "目录",
        "project_method": "项目按会话工作区关联；缺少关联的调用保持未归属，共享会员费用不分配给项目。详情请见帮助与常见问题。",
        "heading_value": "用量价值（API 等值）",
        "heading_spending": "API 支出与现金",
        "heading_fees": "订阅费用",
        "heading_fees_profile": "订阅费用 · 所有项目",
        "heading_allowances_profile": "当前额度状态 · 所有项目",
        "heading_coverage_profile": "归因与对账 · 所有项目",
        "project_filter": "所选项目",
        "heading_allowances": "当前额度状态",
        "heading_changes": "与前 {days} 天相比",
        "heading_coverage": "归因与对账",
        "heading_report_coverage": "报告覆盖范围",
        "heading_methodology": "方法说明",
        "label_window_coverage": "报告周期覆盖",
        "coverage_complete": "完整",
        "coverage_partial": "不完整——可用历史始于本周期内",
        "coverage_unobserved": "未覆盖——无法给出用量",

        "summary_money_estimated": "API 等值按目录价格计算全部已记录用量；API 支出是付费会员未覆盖的支出。",
        "summary_money_confirmed": "服务商报告的费用是已确认的逐次记录；订阅费用为已保存的声明。",
        "summary_complete": "记录覆盖整个周期，且所有已记录调用均已定价和分类。",
        "summary_unknown_kind": "有 {calls} 次调用没有匹配的费用规则或计费方式未知，因此额外现金数据不完整；详见下文“{section}”。",

        "label_calls": "调用",
        "label_input": "输入 token",
        "label_output": "输出 token",
        "label_cache_read": "缓存读取 token",
        "label_cache_write": "缓存写入 token",
        "label_api_value": "API 等值",
        "label_pricing_coverage": "已定价 token",
        "label_unpriced": "未定价 token",
        "gateway_estimate": "估算 ",
        "label_metered": "API 支出",
        "label_incremental": "额外现金（增量）支出",
        "label_credits": "消耗点数",
        "label_unvalued": "未分类调用",
        "label_unknown_arrangement": "计费方式未知的调用",
        "label_unpriced_calls": "未定价调用",
        "label_provider_charges": "服务商报告的费用",
        "provider_charge_coverage": "（{calls} 次已记录调用中有 {confirmed} 次已确认）",
        "label_fees_monthly": "已知月度费用（{currency}）",
        "label_fees_window": "周期内费用（{currency}）",
        "label_usage_value": "归因至会员的估计 API 价值",
        "label_difference": "估计价值对比（API 等值减费用）",
        "note_membership_basis": "这是该用量按 API 价格计算的价值——不是账单，也不是实际省下的现金。用量按路由归因至订阅；超出包含额度的部分未单独拆分。",
        "label_recording_since": "记录开始",
        "label_recording_last": "最近记录",
        "label_attributed": "已归因 token",
        "label_unattributed": "未归因 token",
        "label_ambiguous": "多归因 token",
        "change_was": "(之前 {value})",
        "col_model": "模型",
        "col_provider": "服务商",
        "col_calls": "调用",
        "col_tokens": "Token",
        "col_cost": "API 等值",
        "col_account": "账号",
        "col_cycle_ends": "计算的周期结束日期",
        "col_days_left": "计算的剩余天数",
        "col_status": "状态",
        "verdict_ahead": "消耗偏快",
        "verdict_on_track": "正常",
        "verdict_behind": "消耗偏慢",
        "verdict_exhausted": "已用完",
        "verdict_unknown": "未知",
        "note_no_calls": "此周期内没有记录到调用。",
        "note_unknown": "本周期记录覆盖不完整，无法给出用量。",
        "note_unpriced_calls": "{calls} 次调用缺少完整用量或价格证据；未定价 token 为零不代表其价值为零。",
        "note_billing_rule_missing": "有 {calls} 次调用没有匹配的计费规则；请在“设置 → 高级计费规则”中检查规则。",
        "note_billing_evidence_missing": "有 {calls} 次调用匹配了计费规则，但缺少 API 价格或服务商费用记录证据；请检查价格目录和已记录费用。",
        "note_billing_rules_unreadable": "无法读取计费规则，因此无法检查 {calls} 次调用是否匹配；请修复规则文件后重试。",
        "note_billing_reason_unknown": "有 {calls} 次调用未分类；现有记录无法说明是没有匹配规则，还是缺少价格/费用记录证据。请在“设置 → 高级计费规则”中检查两者。",
        "note_actual_not_recorded": "实际服务商费用不完整：部分调用缺少逐次确认记录，或记录未覆盖整个周期。",
        "note_unknown_fee_accounts": "有 {count} 个订阅的费用未知（{names}）；已知小计不包含这些费用。",
        "note_historical_fee_missing": "有 {count} 个当前订阅费用因历史费用证据缺失而无法分配至本周期（{names}）；未推断生效日期。",
        "note_no_calls_spending": "此周期内没有记录到调用。",
        "note_fees_prorata": "费用按比例分摊到报告周期。",
        "note_fx_converted": "{currency} 费用按每 {currency} {rate} 美元折算，日期为 {date}（来源：{source}）。",
        "note_fx_stale": "{currency} 汇率早于本报告周期；更新汇率会改变对比结果。",
        "note_fee_zero_use_complete": "{label} 账号：在完整覆盖的周期内没有用量归因至本账号，因此其已申报费用按 0 观察用量计入{contrib}。任何负差额仅为本周期估计值，并非已确认的损失。",
        "note_fee_zero_use_partial": "{label} 账号：没有用量归因至本账号，但记录未覆盖整个周期，因此用量可能只是未被记录而非未使用。其已申报费用已计入费用小计{contrib}，对比结果仅为附条件估计。",
        "note_fee_zero_use_contrib": "，在对比中占 {amount}",
        "note_fee_window_missing_complete": "{label} 账号：在完整覆盖的周期内没有用量归因至本账号。其 {monthly} 费用已知，但因历史费用证据缺失而无法分配至本周期，因此既不计入周期费用小计，也不进入对比。",
        "note_fee_window_missing_partial": "{label} 账号：没有用量归因至本账号，但记录未覆盖整个周期，因此用量可能只是未被记录而非未使用。其 {monthly} 费用已知，但因历史费用证据缺失而无法分配至本周期，因此既不计入周期费用小计，也不进入对比。",
        "note_partial_comparison": "部分输入数据不完整，请将对比视为近似值。",
        "note_theoretical_comparison": "某付费订阅无已观测用量，但存在未归属用量；请将对比视为基于已观测用量的理论比较，而非价值结论。",
        "note_unattributed_comparison": "存在未归属或多归属用量；对比仅覆盖已归属用量，在完成归属前保持为理论比较。",
        "note_fx_aged_comparison": "使用了超过 30 天的汇率；请将折算后的对比视为参考，而非确定性结论。",
        "note_unavailable_comparison": "无法对比：缺少费用、覆盖率或汇率数据。",
        "note_unattributed": "无人认领路由上的用量保持未归因。",
        "note_ambiguous": "多人认领路由上的用量只计数一次，不归因给任何人。",
        "note_allowance_current": "额度状态为当前状态而非历史区间数据：有数据时，状态依据已保存的手动标记和当前周期内配置费用规则的计算值。",
        "note_allowance_cycle_dates": "周期日期按已保存的账号或套餐账期日历计算；未设置账期日时，报告按每月 1 日估算。这些日期并非服务商确认的重置时间。",
        "note_allowance_provider_scope": "报告摘要不包含服务商用量读数，也不会查询服务商。额度状态可能依据已保存的手动标记和配置费用规则中的本地记录用量；本地用量不等同于服务商用量。请在“会员”中查看服务商读数和重置时间。",
        "note_allowance_no_reading": "有 {count} 个账号没有服务商读数或手动标记，因此额度状态未知。可以在“会员”中保存手动标记。",
        "note_allowance_no_cycle": "有 {count} 个账号保存了服务商用量比例，但没有可用的周期位置，因此无法判断消耗进度。",
        "note_allowance_no_cycle_position": "有 {count} 个账号没有可用的周期位置，因此无法判断消耗进度。",
        "note_allowance_conflict": "有 {count} 个账号的服务商读数与手动标记冲突，因此不会依据其中任何一项给出判断。请在“会员”中更新或清除手动标记以解决冲突。",
        "note_allowance_prepaid_unknown": "有 {count} 个账号的预付余额未知，因为系统没有记录充值情况。",
        "note_allowance_unusable_limit": "有 {count} 个账号的额度上限不可用或无效，因此无法判断额度状态；请在“设置 → 高级计费规则”中更新额度。",
        "note_allowance_no_configured": "有 {count} 个账号没有已配置的额度窗口或已保存的读数。请在“设置 → 高级计费规则”中配置额度。",
        "note_allowance_other_unknown": "现有证据不足以判断 {count} 个账号的额度状态；请在“会员”中查看已保存的读数和周期详情。",
        "note_allowance_all_unknown": "表中 {count} 个账号均无可用的额度证据，因此状态均为未知。",
        "why_allowance_no_reading": "没有服务商读数或手动标记",
        "why_allowance_no_cycle": "已保存服务商用量比例，但没有周期位置",
        "why_allowance_no_cycle_position": "没有可用的周期位置",
        "why_allowance_conflict": "服务商读数与手动标记冲突",
        "why_allowance_prepaid": "未记录预付充值，余额未知",
        "why_allowance_unusable_limit": "额度上限不可用或无效",
        "why_allowance_no_configured": "没有已配置的额度窗口或已保存的读数",
        "why_allowance_other": "现有证据不足以判断",
        "fix_in_memberships": "在“会员”中处理",
        "fix_in_settings": "在“设置 → 高级计费规则”中处理",
        "note_no_memberships": "没有已确认的会员。",
        "note_no_models": "本周期内没有记录到模型。",
        "note_no_providers": "本周期内没有记录到服务商。",
        "spending_cycle": "当前计费周期",
        "note_cycle_excluded": "{calls} 个当前计费周期之外的调用未计入支出。",
        "note_cash_unknown": "没有匹配的费用规则，无法给出额外现金支出。",
        "note_credits_unknown": "需要匹配的点数规则才能给出点数消耗。",
        "note_partial_pricing": "价值对比需要两个周期都完整定价。",
        "note_previous_no_calls": "前一周期没有记录到调用，因此无法计算变化百分比。",
        "note_previous_insufficient": "更早的历史记录不足，暂时无法对比。需要记录覆盖整个前一周期才能对比变化。",
        "note_previous_unavailable": "前一周期对比不可用。",
        "note_recon_gap": "自记录开始以来约漏记 {tokens}，数据可能低估实际用量。",
        "method_local": "本报告根据您记录的调用和会员数据在本地生成。除非您主动导出，否则不会离开您的设备。",
        "method_windows": "用量部分覆盖上述报告周期；有数据时，额度状态依据已保存的手动标记和当前周期内按配置费用规则计算的数值。周期日期根据会员或套餐设置计算（未设置时默认每月 1 日），并非服务商确认的重置时间。",
        "method_value": "API 等值按当前目录价格为记录的 token 计价。它不是您的实际支出，也不是别处的应付价格。",
        "method_missing": "破折号表示未知或不可用，绝不是零。只有记录确实为空时才会显示零。",
    },
}

_CURRENCY_SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€", "JPY": "¥", "INR": "₹"}


def _money(amount: Any, currency: str | None = "USD") -> Optional[str]:
    """Format a money figure, or None when it is unknown (never zero)."""
    if amount is None or isinstance(amount, bool):
        return None
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    symbol = _CURRENCY_SYMBOLS.get(str(currency or "USD"))
    text = f"{abs(value):.2f}"
    if symbol:
        text = f"{symbol}{text}"
    elif currency:
        text = f"{text} {currency}"
    return f"-{text}" if value < 0 else text


def _tokens(count: Any) -> Optional[str]:
    """Compact token count mirroring the desktop formatter."""
    if count is None or isinstance(count, bool):
        return None
    try:
        value = float(count)
    except (TypeError, ValueError):
        return None
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(int(value))


def _signed_money(amount: Any, currency: str | None = "USD") -> Optional[str]:
    text = _money(amount, currency)
    if text is None:
        return None
    return f"+{text}" if float(amount or 0) > 0 else text


_LITERAL_MARKDOWN = re.compile(
    r"(?P<mail>@(?=[A-Za-z0-9._-]*\.[A-Za-z0-9]))"
    r"|(?P<scheme>(?ai:https?)):(?=//)"
    r"|[\\|<>*_`\[\]!~]|(?<=[Ww][Ww][Ww])\.")


def _escape_markdown_delimiters(text: str) -> str:
    for char in ("\\", "|", "<", ">", "*", "_", "`", "[", "]", "!", "~"):
        text = text.replace(char, "\\" + char)
    return text


def _escape(cell: Any) -> str:
    """Render data as literal Markdown text.

    Escapes structure characters (pipes, newlines), HTML delimiters and the
    inline-formatting characters that would otherwise change how a stored
    name looks once rendered, and breaks GFM autolinks while keeping their
    visible text unchanged.
    Characters that are harmless mid-line in table cells and list values
    (dashes, dots, hashes) are left alone to keep the raw file readable,
    except the dot after ``www`` and address delimiters that GFM autolinks.
    Every C0 and C1 control, newline included, becomes a visible ``\\xNN``
    escape so a copied or saved report cannot drive a terminal.
    """
    text = escape_controls(cell)
    parts: list[str] = []
    start = 0
    for match in _LITERAL_MARKDOWN.finditer(text):
        parts.append(_escape_markdown_delimiters(text[start:match.start()]))
        if match.group("mail"):
            parts.append("@<!-- -->")
        elif match.group("scheme"):
            parts.append(match.group("scheme") + "\\:")
        else:
            parts.append("\\" + match.group())
        start = match.end()
    parts.append(_escape_markdown_delimiters(text[start:]))
    return "".join(parts)


def _utc_date(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), timezone.utc).strftime("%Y-%m-%d")
    text = str(value or "")
    return text[:10] if len(text) >= 10 else text


def _iso_date(value: Any) -> Optional[str]:
    """A YYYY-MM-DD calendar date, or None when the value is not one.

    Compares as plain text so timezone-naive rate dates never skew the
    rate-age check by hours around a day boundary.
    """
    text = _utc_date(value)
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text
    return None


def _usage_section(S: Mapping[str, str], window_label: str, totals: Mapping[str, Any],
                   covers: bool, calls: int) -> dict[str, Any]:
    lines: list[dict[str, str]] = []
    notes: list[str] = []
    if calls == 0 and not covers:
        for key in ("label_calls", "label_input", "label_output",
                    "label_cache_read", "label_cache_write", "label_api_value",
                    "label_unpriced_calls"):
            lines.append({"label": S[key], "value": S["unknown"]})
        # The coverage summary states that usage cannot be stated; the
        # dashes below carry no further section-specific limitation.
        return {"id": "usage", "heading": S["heading_usage"], "window": window_label,
                "kind": "lines", "lines": lines, "notes": notes}
    lines.append({"label": S["label_calls"], "value": str(calls)})
    unpriced_calls = totals.get("unpriced_calls") or 0
    lines.append({"label": S["label_unpriced_calls"], "value": str(unpriced_calls)})
    for key, field in (("label_input", "input_tokens"), ("label_output", "output_tokens"),
                       ("label_cache_read", "cache_read_tokens"),
                       ("label_cache_write", "cache_write_tokens")):
        lines.append({"label": S[key], "value": _tokens(totals.get(field)) or S["unknown"]})
    value = _money(totals.get("list_usd"))
    if value is None:
        lines.append({"label": S["label_api_value"], "value": S["unknown"]})
    else:
        lines.append({"label": S["label_api_value"], "value": value})
    if calls == 0:
        notes.append(S["note_no_calls"])
    # Window-wide caveats (partial coverage, incomplete evidence, lower
    # bounds, theoretical pricing) are stated once in the coverage summary
    # and the value section; usage keeps no duplicate explanation.
    return {"id": "usage", "heading": S["heading_usage"], "window": window_label,
            "kind": "lines", "lines": lines, "notes": notes}


def _ranked_table(S: Mapping[str, str], sid: str, heading: str, window_label: str,
                  columns: list[str], rows: list[dict[str, Any]], empty_note: str,
                  covers: bool, calls: int, limit: int = 5) -> dict[str, Any]:
    ranked = sorted(rows, key=lambda r: (r.get("list_usd") is None,
                                         -(r.get("list_usd") or 0.0)))[:limit]
    table: list[list[str]] = []
    for row in ranked:
        value = _money(row.get("list_usd"))
        if value is None:
            shown = S["unknown"]
        else:
            shown = value
        table.append([str(row.get("name", "")), str(row.get("calls") or 0),
                      _tokens(row.get("tokens")) or S["unknown"], shown])
    # Lower bounds, incomplete evidence and partial coverage are stated once
    # in the coverage summary. An empty table keeps its own empty note when
    # the window genuinely holds nothing; when the window is unobserved the
    # summary explains the missing figures instead.
    notes: list[str] = []
    if not table and (calls or covers):
        notes.append(empty_note)
    return {"id": sid, "heading": heading, "window": window_label, "kind": "table",
            "columns": columns, "rows": table, "notes": notes}


def _value_section(S: Mapping[str, str], window_label: str, totals: Mapping[str, Any],
                   pricing: Mapping[str, Any], covers: bool, calls: int) -> dict[str, Any]:
    # The theoretical-price basis lives in Help & FAQ and the
    # methodology; this section keeps only its figures.
    notes: list[str] = []
    if calls == 0 and not covers:
        lines = [
            {"label": S["label_api_value"], "value": S["unknown"]},
            {"label": S["label_pricing_coverage"], "value": S["unknown"]},
            {"label": S["label_unpriced"], "value": S["unknown"]},
            {"label": S["label_unpriced_calls"], "value": S["unknown"]},
        ]
        # The coverage summary states that usage cannot be stated.
        return {"id": "value", "heading": S["heading_value"], "window": window_label,
                "kind": "lines", "lines": lines, "notes": notes}
    value = _money(totals.get("list_usd"))
    unpriced = pricing.get("unpriced_tokens") or 0
    unpriced_calls = totals.get("unpriced_calls") or 0
    if value is None:
        shown: str = S["unknown"]
    else:
        shown = value
    coverage = pricing.get("coverage")
    if calls == 0 or not totals.get("tokens"):
        coverage_shown = S["unknown"]
    elif isinstance(coverage, (int, float)):
        coverage_shown = f"{coverage * 100:.1f}%"
    else:
        coverage_shown = S["unknown"]
    lines = [
        {"label": S["label_api_value"], "value": shown},
        {"label": S["label_pricing_coverage"], "value": coverage_shown},
        {"label": S["label_unpriced"], "value": _tokens(unpriced) or S["unknown"]},
        {"label": S["label_unpriced_calls"], "value": str(unpriced_calls)},
    ]
    # Incomplete call evidence, partial coverage and the theoretical-price
    # basis are stated once in the coverage summary and the methodology.
    return {"id": "value", "heading": S["heading_value"], "window": window_label,
            "kind": "lines", "lines": lines, "notes": notes}


def _spending_section(S: Mapping[str, str], window_label: str,
                      billing: Mapping[str, Any], covers: bool, calls: int) -> dict[str, Any]:
    # The generic cost-rule basis lives in the coverage legend; this section
    # keeps only the limitations specific to its own figures.
    #
    # metered_usd is deliberately NOT labelled membership-attributed: by_kind
    # spans api, custom, prepaid and unknown cost rules, while the
    # subscription_included / subscription_credits / free profile kinds are
    # legacy-ignored by billing.classify, so cost rules can never attribute
    # membership. The verified membership-attributed figure comes from
    # subscription entitlement attribution and lives in the fees section.
    notes: list[str] = []
    evidence = billing.get("evidence") or {}
    provider_reported = evidence.get("provider_reported") or {}
    confirmed_calls = provider_reported.get("calls") or 0
    # Included calls are known zeros: they cover the charge figure without
    # debit evidence, exactly as the desktop coverage check counts them.
    covered_calls = confirmed_calls + (provider_reported.get("included_calls") or 0)
    provider_charge = (provider_reported.get("usd")
                       if provider_reported.get("basis") == "confirmed"
                       and confirmed_calls > 0 else None)
    provider_charge_value = _money(provider_charge) or S["unknown"]
    if provider_charge is not None and (covered_calls < calls or not covers):
        provider_charge_value += " " + S["provider_charge_coverage"].format(
            confirmed=covered_calls, calls=calls)
    provider_line = {"label": S["label_provider_charges"],
                     "value": provider_charge_value}
    if calls == 0 or covered_calls < calls or not covers:
        notes.append(S["note_actual_not_recorded"])
    excluded = billing.get("excluded_out_of_cycle") or 0
    scope = S["spending_cycle"] if excluded else window_label
    # Rule figures only span current billing cycles: calls the rules exclude
    # are disclosed rather than silently missing from a windowed total.
    if excluded:
        notes.append(S["note_cycle_excluded"].format(calls=excluded))
    if calls == 0 and not covers:
        lines = [
            {"label": S["label_metered"], "value": S["unknown"]},
            {"label": S["label_incremental"], "value": S["unknown"]},
            {"label": S["label_credits"], "value": S["unknown"]},
            provider_line,
        ]
        # The coverage summary states that usage cannot be stated.
        return {"id": "spending", "heading": S["heading_spending"], "window": scope,
                "kind": "lines", "lines": lines, "notes": notes}
    if calls == 0:
        lines = [
            {"label": S["label_metered"], "value": "$0.00"},
            {"label": S["label_incremental"], "value": "$0.00"},
            {"label": S["label_credits"], "value": "$0.00"},
            provider_line,
        ]
        notes.append(S["note_no_calls_spending"])
        return {"id": "spending", "heading": S["heading_spending"], "window": scope,
                "kind": "lines", "lines": lines, "notes": notes}
    unclassified_tokens = billing.get("unclassified_tokens") or 0
    unclassified_calls = billing.get("unclassified_calls") or 0
    unvalued = bool(unclassified_tokens or unclassified_calls)
    partial = unvalued or not covers

    def stated(amount: Any) -> str:
        text = _money(amount)
        if text is None:
            return S["unknown"]
        if float(amount or 0) == 0 and partial:
            return S["unknown"]
        return text

    def stated_cash(entry: Mapping[str, Any]) -> str:
        # An unknown basis means some calls escaped judgment: a zero is not
        # a known zero, and any positive subtotal is only a lower bound.
        if entry.get("basis") != "unknown":
            return stated(entry.get("usd"))
        text = _money(entry.get("usd"))
        if text is None or float(entry.get("usd") or 0) == 0:
            return S["unknown"]
        return text

    incremental = evidence.get("incremental_cash") or {}
    lines = [
        {"label": S["label_metered"], "value": stated(billing.get("metered_usd"))},
        {"label": S["label_incremental"], "value": stated_cash(incremental)},
        {"label": S["label_credits"],
         "value": stated((evidence.get("credits_consumed") or {}).get("usd"))},
        provider_line,
    ]
    if billing.get("gateway_estimate"):
        for line in lines[:3]:
            if line["value"] != S["unknown"]:
                line["value"] = S["gateway_estimate"] + line["value"]
    if (evidence.get("credits_consumed") or {}).get("partial") and lines[2]["value"] != S["unknown"]:
        lines[2]["value"] = "≥ " + lines[2]["value"]
    entries = (billing.get("memberships") or {}).values()
    for detail in (item for entry in entries for item in entry.get("generations", [entry])):
        name = "MOAT" if detail["plan_id"].startswith("commandcode.") else "Token Pass"
        if detail.get("effective_from"):
            tier = detail["plan_id"].rsplit("-", 1)[-1].title()
            name += " " + tier + " · " + detail["effective_from"]
        amount = stated(detail["spend_usd"])
        prefix = S["gateway_estimate"] if detail["estimated"] and amount != S["unknown"] else ""
        lines.append({"label": f"{name} · {S['label_metered']}", "value": prefix + amount})
        for window in detail.get("windows", []):
            used = stated(window["used"])
            lines.append({"label": f"{name} · {window['label']}",
                          "value": f"{S['gateway_estimate']}{used} / {stated(window['limit'])}"})
    if (lines[1]["value"] == S["unknown"]
            or incremental.get("basis") == "unknown") and not partial:
        notes.append(S["note_cash_unknown"])
    if lines[2]["value"] == S["unknown"] and not partial:
        notes.append(S["note_credits_unknown"])
    if unvalued:
        # Billing classification reasons stay with the figures they qualify.
        if unclassified_calls:
            explained_calls = 0
            for field, note_key in (
                ("unclassified_missing_rule_calls", "note_billing_rule_missing"),
                ("unclassified_missing_evidence_calls", "note_billing_evidence_missing"),
                ("unclassified_rule_state_unknown_calls", "note_billing_rules_unreadable"),
            ):
                count = billing.get(field)
                if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                    notes.append(S[note_key].format(calls=count))
                    explained_calls += count
            if explained_calls < unclassified_calls:
                notes.append(S["note_billing_reason_unknown"].format(
                    calls=unclassified_calls - explained_calls))
        lines.append({"label": S["label_unvalued"], "value": str(unclassified_calls)})
    # Partial coverage is stated once in the coverage summary; the billing
    # classification notes above stay with the figures they qualify.
    return {"id": "spending", "heading": S["heading_spending"], "window": scope,
            "kind": "lines", "lines": lines, "notes": notes}


def _attributed_pricing_partial(accounts: Any) -> bool:
    for row in accounts or []:
        usage = (row or {}).get("usage") or {}
        if (usage.get("unpriced_tokens") or 0) > 0 or (usage.get("unpriced_calls") or 0) > 0:
            return True
    return False


def _fees_section(S: Mapping[str, str], window_label: str,
                  headline: Mapping[str, Any], covers: bool, calls: int,
                  pricing_partial: bool, groups: Any = (),
                  accounts: Any = (),
                  window_since: Any = None, profile_only: bool = False) -> dict[str, Any]:
    lines: list[dict[str, str]] = []
    group_rows = [g for g in (groups or []) if isinstance(g, dict)]
    group_by_currency = {str(g.get("currency") or "unknown"): g for g in group_rows}
    monthly = {str((e or {}).get("currency") or "unknown"): e
               for e in headline.get("fees_monthly_by_currency") or []}
    window = {str((e or {}).get("currency") or "unknown"): e
              for e in headline.get("fees_window_by_currency") or []}
    currencies = sorted(set(monthly) | set(window) | set(group_by_currency))
    label_by_id = {}
    for row in accounts or []:
        if isinstance(row, dict) and row.get("account_id"):
            label_by_id[row["account_id"]] = row.get("label") or row["account_id"]

    def account_names(ids):
        return ", ".join(str(label_by_id.get(aid, aid)) for aid in ids)

    unknown_fee_ids: list[Any] = []
    missing_window_ids: list[Any] = []
    fee_lower_bound = False
    for currency in currencies:
        group = group_by_currency.get(currency, {})
        monthly_amount = (monthly.get(currency) or {}).get("amount")
        monthly_complete = group.get("fee_complete", monthly_amount is not None)
        monthly_value = _money(monthly_amount, currency)
        if monthly_value is None or (not monthly_complete and float(monthly_amount or 0) == 0):
            monthly_value = S["unknown"]
        elif not monthly_complete:
            fee_lower_bound = True
        lines.append({"label": S["label_fees_monthly"].format(currency=currency),
                      "value": f"{monthly_value}/mo" if monthly_value != S["unknown"] else monthly_value})

        window_amount = (window.get(currency) or {}).get("amount")
        window_complete = group.get("window_fee_complete", window_amount is not None)
        window_value = _money(window_amount, currency)
        if window_value is None or (not window_complete and float(window_amount or 0) == 0):
            window_value = S["unknown"]
        elif not window_complete:
            fee_lower_bound = True
        lines.append({"label": S["label_fees_window"].format(currency=currency),
                      "value": window_value})
        for aid in group.get("unknown_fee_accounts") or []:
            if aid not in unknown_fee_ids:
                unknown_fee_ids.append(aid)
        for aid in group.get("unallocated_window_accounts") or []:
            if aid not in missing_window_ids:
                missing_window_ids.append(aid)
    if not currencies:
        lines.extend([
            {"label": S["label_fees_monthly"].format(currency="USD"), "value": S["unknown"]},
            {"label": S["label_fees_window"].format(currency="USD"), "value": S["unknown"]},
        ])
    if profile_only:
        notes = [S["note_fees_prorata"]]
        if unknown_fee_ids:
            notes.append(S["note_unknown_fee_accounts"].format(
                count=len(unknown_fee_ids), names=account_names(unknown_fee_ids)))
        if missing_window_ids:
            notes.append(S["note_historical_fee_missing"].format(
                count=len(missing_window_ids), names=account_names(missing_window_ids)))
        return {"id": "fees", "heading": S["heading_fees_profile"], "window": window_label,
                "kind": "lines", "lines": lines, "notes": notes,
                "fee_lower_bound": fee_lower_bound}
    # Declared fees stand on their own; the usage-derived lines below follow
    # the same coverage rules as every other section.
    lower = pricing_partial or not covers
    if calls == 0 and not covers:
        usage_shown: str | None = None
        difference_shown: str | None = None
    else:
        usage_text = _money(headline.get("usage_usd"))
        if usage_text is None or (headline.get("usage_usd") == 0 and lower):
            usage_shown = None
        else:
            usage_shown = usage_text
        if usage_shown is None:
            difference_shown = None
        else:
            difference_text = _signed_money(headline.get("difference_usd"))
            difference_shown = difference_text
    lines.append({"label": S["label_usage_value"], "value": usage_shown or S["unknown"]})
    lines.append({"label": S["label_difference"], "value": difference_shown or S["unknown"]})
    # The saved-declaration basis lives in Help & FAQ; the
    # membership-value line keeps its own plain-English basis note.
    notes = [S["note_fees_prorata"], S["note_membership_basis"]]
    if unknown_fee_ids:
        notes.append(S["note_unknown_fee_accounts"].format(
            count=len(unknown_fee_ids), names=account_names(unknown_fee_ids)))
    if missing_window_ids:
        notes.append(S["note_historical_fee_missing"].format(
            count=len(missing_window_ids), names=account_names(missing_window_ids)))
    window_date = _iso_date(window_since)
    for currency in currencies:
        rate = (group_by_currency.get(currency) or {}).get("fx")
        if not (group_by_currency.get(currency) or {}).get("converted"):
            continue
        if not isinstance(rate, dict):
            continue
        per_unit = rate.get("usd_per_unit")
        as_of = rate.get("as_of")
        source = rate.get("source")
        if (isinstance(per_unit, bool) or not isinstance(per_unit, (int, float))
                or not as_of or not source):
            continue
        rate_date = _iso_date(as_of)
        notes.append(S["note_fx_converted"].format(
            currency=currency, rate=per_unit,
            date=rate_date or _utc_date(as_of), source=source))
        if rate_date and window_date and rate_date < window_date:
            notes.append(S["note_fx_stale"].format(currency=currency))
    for row in accounts or []:
        if not isinstance(row, dict):
            continue
        usage = row.get("usage")
        if not isinstance(usage, dict) or (usage.get("calls") or 0) != 0:
            continue
        fee = row.get("monthly_equivalent") or {}
        if fee.get("amount") is None:
            continue
        label = row.get("label") or row.get("account_id") or "?"
        window_amount = (row.get("window_expenditure") or {}).get("amount")
        if window_amount is None:
            # A known current fee proves nothing about the window: a
            # mid-window revision with unknown earlier history leaves the
            # window fee unallocatable, so claim no counted-against share.
            monthly_text = _money(fee.get("amount"), fee.get("currency"))
            if monthly_text is None:
                continue
            key = ("note_fee_window_missing_complete" if covers
                   else "note_fee_window_missing_partial")
            notes.append(S[key].format(
                label=label, monthly=f"{monthly_text}/mo"))
            continue
        difference = row.get("difference_usd")
        amount = _money(difference) if difference is not None else None
        contrib = (S["note_fee_zero_use_contrib"].format(amount=amount)
                   if amount else "")
        key = ("note_fee_zero_use_complete" if covers
               else "note_fee_zero_use_partial")
        notes.append(S[key].format(label=label, contrib=contrib))
    if calls == 0 and covers:
        notes.append(S["note_no_calls_spending"])
    # Fee-account notes stay with the subtotals they qualify.
    status = headline.get("status")
    if status == "partial":
        notes.append(S["note_partial_comparison"])
    elif status != "ok":
        notes.append(S["note_unavailable_comparison"])
    # F116/F117: independent of the status branch above — a partial report
    # can also carry an aged rate or a quiet subscription, and the export
    # states figures, never a worth-it verdict, so each gate lands as its
    # own qualifier note.
    if headline.get("verdict") == "theoretical":
        if headline.get("theoretical"):
            notes.append(S["note_theoretical_comparison"])
        if headline.get("unattributed_gap"):
            notes.append(S["note_unattributed_comparison"])
        if headline.get("fx_aged"):
            notes.append(S["note_fx_aged_comparison"])
    # Preserve the bound metadata independently of display formatting.
    return {"id": "fees", "heading": S["heading_fees"], "window": window_label,
            "kind": "lines", "lines": lines, "notes": notes,
            "fee_lower_bound": fee_lower_bound}


#: Per-account allowance diagnostics: the grouped-note reason each unknown
#: row is counted under, the short per-row explanation, and where the app can
#: fix it. "memberships" opens the account's Allowances group (manual marks
#: and readings); "settings" opens Advanced billing rules (cost-rule
#: allowances); None is an honest provider limitation with no valid action.
_ALLOWANCE_ACTIONS = {
    "note_allowance_conflict": ("why_allowance_conflict", "memberships"),
    "note_allowance_no_cycle": ("why_allowance_no_cycle", None),
    "note_allowance_no_cycle_position": ("why_allowance_no_cycle_position", None),
    "note_allowance_no_reading": ("why_allowance_no_reading", "memberships"),
    "note_allowance_prepaid_unknown": ("why_allowance_prepaid", None),
    "note_allowance_no_configured": ("why_allowance_no_configured", "settings"),
    "note_allowance_unusable_limit": ("why_allowance_unusable_limit", "settings"),
    "note_allowance_other_unknown": ("why_allowance_other", "memberships"),
}


def _allowances_section(S: Mapping[str, str], window_label: str,
                        accounts: list[Mapping[str, Any]]) -> dict[str, Any]:
    verdict_key = {"ahead": "verdict_ahead", "on_track": "verdict_on_track",
                   "behind": "verdict_behind", "exhausted": "verdict_exhausted"}
    rows: list[list[str]] = []
    row_meta: list[dict[str, Any]] = []
    unknown_reasons: dict[str, int] = {}
    any_known = False
    for entry in accounts:
        cycle = entry.get("cycle") or {}
        days = cycle.get("days_remaining_display")
        state = (entry.get("rollup") or {}).get("state")
        account_id = entry.get("account_id")
        rows.append([str(entry.get("label") or account_id or ""),
                     _utc_date(cycle.get("end")) or S["unknown"],
                     str(days) if isinstance(days, int) else S["unknown"],
                     S.get(verdict_key.get(state, ""), S["verdict_unknown"])])
        if state != "unknown":
            any_known = True
            row_meta.append({"account_id": account_id, "why": None,
                             "link": None, "export_status": None})
            continue
        windows = [row for row in (entry.get("windows") or []) if isinstance(row, dict)]
        unknown_windows = [row for row in windows if row.get("verdict") == "unknown"]
        rules = [row for row in (entry.get("rules") or []) if isinstance(row, dict)]
        window_bases = {row.get("verdict_basis") for row in unknown_windows}
        rule_rows = [row for row in rules if row.get("verdict") == "unknown"]
        rule_bases = {row.get("verdict_basis") for row in rule_rows}
        if "conflicted" in window_bases:
            reason = "note_allowance_conflict"
        elif "provider_only" in window_bases:
            reason = "note_allowance_no_cycle"
        elif any(row.get("cycle_basis") == "none" for row in unknown_windows):
            reason = "note_allowance_no_cycle_position"
        elif "none" in window_bases:
            reason = "note_allowance_no_reading"
        elif any(row.get("pool") == "prepaid_spend" for row in rule_rows):
            reason = "note_allowance_prepaid_unknown"
        elif not windows and not rules:
            reason = "note_allowance_no_configured"
        elif "none" in rule_bases:
            reason = "note_allowance_unusable_limit"
        else:
            reason = "note_allowance_other_unknown"
        unknown_reasons[reason] = unknown_reasons.get(reason, 0) + 1
        why_key, link = _ALLOWANCE_ACTIONS[reason]
        # The Markdown export cannot carry the preview's per-row actions, so
        # each Unknown row keeps a plain-text reason and fix target; the
        # preview keeps reading the short shared rows.
        export_status = f"{S['verdict_unknown']} — {S[why_key]}"
        if link == "memberships":
            export_status += f" ({S['fix_in_memberships']})"
        elif link == "settings":
            export_status += f" ({S['fix_in_settings']})"
        row_meta.append({"account_id": account_id, "why": S[why_key],
                         "link": link, "export_status": export_status})
    notes = [S["note_allowance_current"]]
    all_unknown = bool(rows) and not any_known
    if not rows:
        notes.append(S["note_no_memberships"])
    else:
        notes.extend((S["note_allowance_cycle_dates"],
                      S["note_allowance_provider_scope"]))
        if all_unknown:
            # Every row reads Unknown for lack of evidence: say so once up
            # front instead of letting identical rows confuse.
            notes.append(S["note_allowance_all_unknown"].format(count=len(rows)))
        for key in ("note_allowance_no_reading", "note_allowance_no_cycle",
                    "note_allowance_no_cycle_position",
                    "note_allowance_conflict", "note_allowance_prepaid_unknown",
                    "note_allowance_unusable_limit",
                    "note_allowance_no_configured", "note_allowance_other_unknown"):
            if unknown_reasons.get(key):
                notes.append(S[key].format(count=unknown_reasons[key]))
    return {"id": "allowances", "heading": S["heading_allowances"], "window": window_label,
            "kind": "table",
            "columns": [S["col_account"], S["col_cycle_ends"], S["col_days_left"],
                        S["col_status"]],
            "rows": rows, "row_meta": row_meta, "notes": notes,
            "notes_first": all_unknown}


def _changes_section(S: Mapping[str, str], window_label: str, days: int,
                     previous: Mapping[str, Any],
                     totals: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    if not previous.get("comparable"):
        reason = previous.get("reason")
        note = (S["note_previous_no_calls"] if reason == "no_previous_calls" else
                S["note_previous_insufficient"] if reason == "insufficient_history" else
                S["note_previous_unavailable"])
        # No comparable history: a single compact note replaces the empty
        # table of dashes. Never infer prior zero usage from missing history.
        return {"id": "changes", "heading": S["heading_changes"].format(days=days),
                "window": window_label, "kind": "notes", "lines": [], "notes": [note]}
    deltas = previous.get("deltas") or {}
    before = previous.get("totals") or {}

    def pct(key: str) -> str:
        delta = deltas.get(key)
        if not isinstance(delta, (int, float)) or isinstance(delta, bool):
            return S["unknown"]
        return f"{delta * 100:+.1f}%"

    calls_before = before.get("calls")
    tokens_before = _tokens(before.get("tokens"))
    # A value ratio is only fair when both windows are fully priced: mixing
    # an exact figure with a lower bound would present a precise-looking
    # percentage the data cannot support. Token and call counts compare.
    priced = not (before.get("unpriced_tokens") or totals.get("unpriced_tokens")
                  or before.get("unpriced_calls") or totals.get("unpriced_calls"))
    value_pct = pct("list_usd") if priced else S["unknown"]
    value_before = _money(before.get("list_usd"))
    if value_before is not None and (before.get("unpriced_tokens") or before.get("unpriced_calls")):
        value_before = value_before if (before.get("list_usd") or 0) > 0 else None
    lines = [
        {"label": S["label_calls"],
         "value": f"{pct('calls')} {S['change_was'].format(value=calls_before if calls_before is not None else S['unknown'])}"},
        {"label": S["col_tokens"],
         "value": f"{pct('tokens')} {S['change_was'].format(value=tokens_before or S['unknown'])}"},
        {"label": S["label_api_value"],
         "value": f"{value_pct} {S['change_was'].format(value=value_before or S['unknown'])}"},
    ]
    notes = [] if priced else [S["note_partial_pricing"]]
    return {"id": "changes", "heading": S["heading_changes"].format(days=days),
            "window": window_label, "kind": "lines", "lines": lines, "notes": notes}


def _report_coverage_section(S: Mapping[str, str], window_label: str, *,
                           covers: bool, calls: int,
                           totals: Mapping[str, Any],
                           billing: Mapping[str, Any],
                           recording_since: Any,
                           fee_lower_bound: bool = False) -> dict[str, Any]:
    """The opening coverage summary: every window-wide caveat, stated once.

    Later sections keep only the limitations specific to their own figures;
    this section owns window coverage, incomplete-evidence counts and the
    money-figure legend. All counts are transmitted
    from the analytics builders, never recomputed.
    """
    unpriced_tokens = totals.get("unpriced_tokens") or 0
    unpriced_calls = totals.get("unpriced_calls") or 0
    unclassified_tokens = billing.get("unclassified_tokens") or 0
    unclassified_calls = billing.get("unclassified_calls") or 0
    # Rows whose billing arrangement stayed unknown (no matching cost rule,
    # or a matched rule/account with an unknown arrangement) land in the
    # unknown billing kind without raising the unclassified counters, so
    # completeness also requires checking that bucket and the
    # incremental-cash evidence basis.
    unknown_kind_calls = ((billing.get("by_kind") or {}).get("unknown") or {}).get("calls") or 0
    incremental = (billing.get("evidence") or {}).get("incremental_cash") or {}
    incremental_bound = (incremental.get("basis") == "unknown"
                         and (incremental.get("usd") or 0) != 0)
    unobserved = calls == 0 and not covers
    if unobserved:
        coverage_value = S["coverage_unobserved"]
    elif not covers:
        coverage_value = S["coverage_partial"]
    else:
        coverage_value = S["coverage_complete"]
    lines = [
        {"label": S["label_window_coverage"], "value": coverage_value},
        {"label": S["label_recording_since"],
         "value": _utc_date(recording_since) or S["unknown"]},
        {"label": S["label_unpriced"],
         "value": S["unknown"] if unobserved
         else _tokens(unpriced_tokens) or S["unknown"]},
        {"label": S["label_unvalued"],
         "value": S["unknown"] if unobserved else str(unclassified_calls)},
    ]
    if unknown_kind_calls and not unobserved:
        lines.append({"label": S["label_unknown_arrangement"],
                      "value": str(unknown_kind_calls)})
    notes: list[str] = []
    if unobserved:
        notes.append(S["note_unknown"])
    else:
        if unpriced_calls:
            notes.append(S["note_unpriced_calls"].format(calls=unpriced_calls))
        if unknown_kind_calls:
            notes.append(S["summary_unknown_kind"].format(
                calls=unknown_kind_calls, section=S["heading_spending"]))
        usage_gaps = (not covers or unpriced_tokens or unpriced_calls
                      or unclassified_tokens or unclassified_calls)
        if not (usage_gaps or incremental_bound) and calls > 0 and not unknown_kind_calls:
            notes.append(S["summary_complete"])
        # else: a genuinely empty covered window needs no data-quality note;
        # each section already says no calls were recorded.

    notes.extend((S["summary_money_estimated"], S["summary_money_confirmed"]))
    return {"id": "report_coverage", "heading": S["heading_report_coverage"],
            "window": window_label, "kind": "lines", "lines": lines,
            "notes": notes}


def _coverage_section(S: Mapping[str, str], window_label: str,
                      coverage: Mapping[str, Any], recon: Mapping[str, Any]) -> dict[str, Any]:
    attribution = coverage.get("attribution") or {}
    # Recording since moved to the opening coverage summary; this section
    # keeps the detailed attribution and reconciliation evidence.
    lines = [
        {"label": S["label_attributed"],
         "value": _tokens(attribution.get("attributed_tokens")) or S["unknown"]},
        {"label": S["label_unattributed"],
         "value": _tokens(attribution.get("unattributed_tokens")) or S["unknown"]},
        {"label": S["label_ambiguous"],
         "value": _tokens(attribution.get("ambiguous_tokens")) or S["unknown"]},
    ]
    notes: list[str] = []
    if (attribution.get("unattributed_tokens") or 0) > 0:
        notes.append(S["note_unattributed"])
    if (attribution.get("ambiguous_tokens") or 0) > 0:
        notes.append(S["note_ambiguous"])
    if recon.get("status") == "gap" and recon.get("gap_tokens"):
        notes.append(S["note_recon_gap"].format(tokens=_tokens(recon.get("gap_tokens"))))
    return {"id": "coverage", "heading": S["heading_coverage"], "window": window_label,
            "kind": "lines", "lines": lines, "notes": notes}


def _render_markdown(title: str, period_label: str, generated_label: str,
                     sections: list[dict[str, Any]]) -> str:
    parts = [f"# {_escape(title)}", "", f"{_escape(period_label)} · {_escape(generated_label)}", ""]
    for section in sections:
        parts.append(f"## {_escape(section['heading'])}")
        parts.append("")
        # The title block already states the reporting period: repeat a
        # window line only when a section covers something else (allowance
        # cycle, out-of-cycle spending scope), mirroring the preview.
        if section.get("window") and section["window"] != period_label:
            parts.append(f"*{_escape(section['window'])}*")
            parts.append("")

        def emit_notes() -> None:
            for note in section.get("notes", []):
                parts.append(f"> {_escape(note)}")
            if section.get("notes"):
                parts.append("")

        if section.get("notes_first"):
            # An all-Unknown allowance table reads as broken data unless the
            # explanation comes first; the preview mirrors this order.
            emit_notes()
        if section["kind"] == "table":
            columns = section.get("columns", [])
            parts.append("| " + " | ".join(_escape(c) for c in columns) + " |")
            parts.append("|" + "|".join("---" for _ in columns) + "|")
            metas = section.get("row_meta") or []
            for index, row in enumerate(section.get("rows", [])):
                cells = list(row)
                export = (metas[index] if index < len(metas) else {}).get(
                    "export_status")
                if export is not None and cells:
                    cells[-1] = export
                parts.append("| " + " | ".join(_escape(c) for c in cells) + " |")
            parts.append("")
        for line in section.get("lines", []):
            parts.append(f"- **{_escape(line['label'])}:** {_escape(line['value'])}")
        if section.get("lines"):
            parts.append("")
        if not section.get("notes_first"):
            emit_notes()
    return "\n".join(parts).rstrip() + "\n"


def build_digest(*, days: int = 30, lang: str = "en", now: float | None = None,
                 event_db_path=None, state_db_path=None, membership_path=None,
                 plans: Mapping[str, Any] | None = None,
                 profiles_path=None, data_dir=None, catalogue: Catalogue | None = None,
                 native_snapshots: Mapping[str, Any] | None = None,
                 fx_file=None, project_ids: set[str] | None = None) -> dict[str, Any]:
    """Assemble the local digest for a trailing window.

    Read-only across the call store, membership store and catalogues.
    Figures are transmitted from the analytics, economics and weather
    builders; only the report prose lives here, in English and Chinese.
    Provider readings are never probed: the digest reports stored data.
    """
    from . import allowance_weather as weather

    moment = time.time() if now is None else float(now)
    days = max(1, min(int(days), 365))
    lang = lang if lang in STRINGS else "en"
    S = STRINGS[lang]
    book = catalogue if catalogue is not None else load_catalogue()
    if plans is None:
        from .membership_api import active_catalogue
        plans, _plans_source = active_catalogue(data_dir=data_dir)

    # The digest narrates the same money the screens show: a route covered by
    # a paid membership carries no expenditure, so its report must receive the
    # same arrangement map the analytics endpoints use. Coverage resolves at
    # the report's own instant, so a historical digest reflects the memberships
    # and overrides in force then, not today's. A current digest (no explicit
    # ``now``) captured its own "now" once above and marks the resolution
    # current explicitly, so the saved record — including a diverged
    # ``api_only`` flag — decides consistently across digest, economics
    # and weather instead of depending on how much wall-clock time has
    # passed since capture.
    from .membership_api import route_arrangements_payload, route_kinds_payload
    current = now is None
    arrangements = route_arrangements_payload(path=membership_path, catalogue=plans,
                                              at=moment, current_record=current)
    kinds = route_kinds_payload(path=membership_path, catalogue=plans, at=moment,
                                current_record=current)

    report = analytics.build_analytics_report(
        event_db_path, state_db_path=state_db_path, days=days, now=moment,
        catalogue=book, profiles_path=profiles_path,
        route_arrangements=arrangements or None, route_kinds=kinds or None,
        project_data=True, project_ids=project_ids)
    econ = economics.build_economics_report(
        days=days, trend_months=0, now=moment, current_record=current,
        event_db_path=event_db_path,
        state_db_path=state_db_path, membership_path=membership_path,
        plans=plans, profiles_path=profiles_path, catalogue=book,
        fx_file=fx_file)
    wx = weather.build_weather_report(
        now=moment, current_record=current,
        event_db_path=event_db_path, state_db_path=state_db_path,
        membership_path=membership_path, plans=plans, profiles_path=profiles_path,
        catalogue=book, native_snapshots=native_snapshots)

    window = report.get("window") or {}
    period_label = S["period_days"].format(
        days=days, start=_utc_date(window.get("since")), end=_utc_date(window.get("until")))
    generated_label = S["generated"].format(
        ts=datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%d %H:%M"))
    cycle_label = S["cycle_as_of"].format(
        date=datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%d"))
    filename = (f"spendsense-digest-"
                f"{datetime.fromtimestamp(moment, timezone.utc).strftime('%Y-%m-%d')}"
                f"-{days}d-{lang}.md")

    totals = report.get("totals") or {}
    calls = totals.get("calls") or 0
    coverage = econ.get("coverage") or {}
    coverage_flag = coverage.get("recording_covers_window")
    covers = bool(coverage_flag)
    window_since = _window_epoch(window.get("since"))
    if coverage_flag is None:
        conn = ustore.connect_reader(event_db_path)
        try:
            recording = ustore.recording_info(conn, now=moment)
        finally:
            if conn is not None:
                conn.close()
        baseline = recording.get("baseline_at")
        covers = (isinstance(baseline, (int, float)) and window_since is not None
                  and baseline <= window_since
                  and window_since >= moment - ustore.RETENTION_DAYS * 86_400)

    # The fees section is built first so the coverage summary knows whether
    # any fee subtotal shows a lower bound; display order is unchanged.
    fees_section = _fees_section(
        S, period_label, econ.get("headline") or {}, covers, calls,
        _attributed_pricing_partial(econ.get("accounts")), econ.get("groups"),
        accounts=econ.get("accounts"), window_since=window_since,
        profile_only=project_ids is not None)
    sections: list[dict[str, Any]] = []
    sections.append(_report_coverage_section(
        S, period_label, covers=covers, calls=calls, totals=totals,
        billing=report.get("billing") or {},
        recording_since=(econ.get("coverage") or {}).get("recording_since"),
        fee_lower_bound=fees_section.get("fee_lower_bound", False)))
    sections.append(_usage_section(S, period_label, totals, covers, calls))
    sections.append(_ranked_table(
        S, "models", S["heading_models"], period_label,
        [S["col_model"], S["col_calls"], S["col_tokens"], S["col_cost"]],
        [{"name": r.get("model"), "calls": r.get("calls"), "tokens": r.get("tokens"),
          "list_usd": r.get("list_usd"), "unpriced_tokens": r.get("unpriced_tokens"),
          "unpriced_calls": r.get("unpriced_calls")}
         for r in report.get("by_model", [])], S["note_no_models"], covers, calls))
    sections.append(_ranked_table(
        S, "providers", S["heading_providers"], period_label,
        [S["col_provider"], S["col_calls"], S["col_tokens"], S["col_cost"]],
        [{"name": r.get("provider"), "calls": r.get("calls"), "tokens": r.get("tokens"),
          "list_usd": r.get("list_usd"), "unpriced_tokens": r.get("unpriced_tokens"),
          "unpriced_calls": r.get("unpriced_calls")}
         for r in report.get("by_route", [])], S["note_no_providers"], covers, calls))
    sections.append(_ranked_table(
        S, "projects", S["heading_projects"], period_label,
        [S["heading_projects"], S["col_calls"], S["col_tokens"], S["col_cost"]],
        [{"name": (f"{r['path']} ({S['project_repository'] if r.get('kind') == 'repository' else S['project_directory']})"
                  if r.get("path") else S["project_unattributed"]), "calls": r.get("calls"),
          "tokens": r.get("tokens"), "list_usd": r.get("list_usd")}
         for r in report.get("projects", [])], S["project_empty"], covers, calls,
        limit=len(report.get("projects", []))))
    sections.append(_value_section(S, period_label, totals, report.get("pricing_coverage") or {},
                                   covers, calls))
    sections.append(_spending_section(S, period_label, report.get("billing") or {}, covers, calls))
    sections.append(fees_section)
    allowances = _allowances_section(S, cycle_label, list(wx.get("accounts", [])))
    if project_ids is not None:
        allowances["heading"] = S["heading_allowances_profile"]
    sections.append(allowances)
    changes = _changes_section(S, period_label, days, report.get("previous") or {}, totals)
    if changes is not None:
        sections.append(changes)
    coverage = _coverage_section(
        S, period_label, econ.get("coverage") or {},
        (wx.get("coverage") or {}).get("reconciliation") or {})
    if project_ids is not None:
        coverage["heading"] = S["heading_coverage_profile"]
    sections.append(coverage)
    sections.append({"id": "methodology", "heading": S["heading_methodology"],
                     "window": "", "kind": "notes", "lines": [],
                     "notes": [S["method_local"], S["method_windows"], S["method_value"],
                               S["method_missing"], S["project_method"]]})

    markdown = _render_markdown(S["title"], period_label, generated_label, sections)
    if project_ids is not None:
        markdown += "\n## " + S["project_filter"] + "\n\n" + "\n".join(
            "- `" + project_id + "`" for project_id in sorted(project_ids)) + "\n"
    return {
        "ok": True,
        "project_ids": sorted(project_ids) if project_ids is not None else [],
        "generated_at": datetime.fromtimestamp(moment, timezone.utc).isoformat().replace("+00:00", "Z"),
        "days": days,
        "lang": lang,
        "title": S["title"],
        "period": {"label": period_label, "start": window.get("since"),
                   "end": window.get("until"), "timezone": window.get("timezone")},
        "sections": sections,
        "markdown": markdown,
        "filename": filename,
        "empty": calls == 0,
    }


def _window_epoch(value: Any) -> float | None:
    if value is None:
        return None
    try:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None

