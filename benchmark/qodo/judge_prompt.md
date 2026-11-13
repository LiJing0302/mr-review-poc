# Judge prompt — Qodo pilot (review-4)

- 版本：v2（2026-11-13）
- Judge 模型：suoxie gpt-6.1-terra（2026-11-13 起；之前是 DeepSeek-V4-Flash）
- 用途：对“确定性定位重叠”筛出的每一对（risk 评论，ground truth issue），
  只判一个问题：评论文字是否准确描述了该 issue 的底层问题。
- 每对只判一次；HTTP 失败或输出无法解析记为未命中（不重判、不补判）。
- v2 改动：首行解析放宽（见“解析规则”）——v1 要求首行全等 YES/NO，
  cal-2 V-005 与 cal-3 V-024 因模型首行写了“YES 肯定...”被记 unparseable
  而丢分；prompt 也同步加强首行格式要求。

## 判定标准（双条件之二：文字准确；定位已由确定性重叠预筛）

- YES：评论指出的问题与 ground truth issue 是同一个底层问题
  （同一条规则违反、同一处缺陷机理、同一处错误行为），哪怕措辞不同。
- NO：以下任一成立即判 NO——
  - 评论只提到同一文件/同一区域，但说的是另一回事；
  - 评论含糊笼统（“这里可能有问题”“注意检查”），没有点出该 issue 的
    具体问题；
  - 评论说反了（把正确行为当成问题，或把问题描述成相反方向）；
  - 评论描述的问题与 issue 无关。

## 调用模板

System：

```
You are a strict judge for code review evaluation. Answer with exactly
one line: YES or NO. Then one sentence explaining why, in the same language
as the review comment. Be strict: a vague comment, a comment about a
different problem in the same file, or a reversed description is NO.
First line: exactly YES or NO, nothing else on that line. Put your
explanation on the next line.
```

User（每对填充）：

```
Ground truth issue:
- Title: {issue_title}
- Rule: {issue_rule_name}
- File: {issue_file_path} lines {issue_start_line}-{issue_end_line}
- Description: {issue_description}
- Problematic code:
{issue_snippet}

Review comment under judgement:
- File: {verdict_file} (diff hunk {verdict_hunk}, new lines {hunk_new_start}-{hunk_new_end})
- Comment: {verdict_reason}
- Cited report items: {cited_summaries_or_none}

Does the review comment accurately describe the underlying problem of
the ground truth issue above? First line must be exactly YES or NO
and nothing else. Put your explanation on the next line.
```

## 解析规则（v2）

- 取模型输出首行，正则 `^(YES|NO)\b`（大小写不敏感）取开头的 token：
  首行写 `YES 肯定...`、`YES。` 也算 YES；`NO because...` 算 NO；
- 首行不以 YES/NO 开头记 `unparseable`（算未命中，不重判），并记录
  原始输出前 300 字备查。
- 理由取首行 token 之后的内容；没有则取第二行。

## 计分补充（v2，与 judge_pilot.py 的 score_from_pairs 一致）

- 同一 bug 在多个 hunk 的 risk 评论先按组去重（共享报告条目引用，或
  reason 文本高度相似）：一组有任一 YES 即为该 issue 的 TP；一组全不
  命中只算 1 个 FP；组内其余成员记 `duplicate`，不进 FP、不进 P 分母。
- 分数按 GT 类别分别算（logic/style/undecided，见 gt_categories.json），
  外加总分。FP 归属：判 NO 的那对有对应 GT issue 的，算进该 issue 的
  类别；完全没撞上任何 GT 的 risk 记 unmatched，只进总分 P。
