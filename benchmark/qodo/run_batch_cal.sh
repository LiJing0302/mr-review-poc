#!/bin/bash
# Qodo 先导批量：cal.com PR #1-#16，全量流程（suoxie gpt-6.1-terra）+ 逐个 judge。
# 顺序跑，不并行；每 PR 失败重跑一次（已有 report.json 时只重试评审员），
# 仍失败记 FAILED 继续下一个。绝不在日志里打印 API key（不加 set -x，
# 不打印环境；驱动脚本本身也不输出 key）。
# Mac 也能直接跑：.env.review4-test 只在沙箱存在时才 source（Mac 上 key
# 直接 export 到 shell 里）；run_one_pr.py / judge_pilot.py 的默认模型配置
# 会自动选（沙箱 models.test.json，没有时走 examples/models.json）。
cd ~/workspace/mr-review-poc-impl || exit 1
if [ -f .env.review4-test ]; then set -a; . ./.env.review4-test; set +a; fi
PROGRESS=benchmark/qodo/batch_progress.md
# 日志放工作区内（大盘、持久化）：/tmp 是 tmpfs，VM 重启会清空，
# 2026-11-13 04:50 UTC 实测重启丢过一次 /tmp 日志。
LOGDIR=benchmark/qodo/batch_logs
mkdir -p "$LOGDIR"
if [ ! -f "$PROGRESS" ]; then
  {
    echo "# Qodo 先导批量进度（cal.com，suoxie gpt-6.1-terra，全量流程）"
    echo ""
    echo "开始：$(date '+%Y-%m-%d %H:%M:%S %Z')；每 PR 先 run_one_pr.py 再 judge_pilot.py；"
    echo "run 失败重跑一次（已有 report.json 时只重试评审员），仍失败记 FAILED 继续下一个。"
    echo ""
    echo "| PR | GT | risk | TP | FP | FN | P | R | F1 | review_s | 状态 |"
    echo "|----|----|------|----|----|----|---|---|----|----------|------|"
  } > "$PROGRESS"
fi

for N in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16; do
  WORK="benchmark/qodo/runs/cal-$N"
  # 可断点续跑：已有 judge.json 且 pilot_results 里有该 PR，跳过。
  if [ -f "$WORK/judge.json" ] && python3 -c "
import json, sys
d = json.load(open('benchmark/qodo/pilot_results.json'))
sys.exit(0 if 'cal-$N' in d.get('prs', {}) else 1)" 2>/dev/null; then
    echo "[$(date +%H:%M:%S)] PR #$N already scored, skipping" | tee -a "$LOGDIR/batch.log"
    continue
  fi
  echo "[$(date +%H:%M:%S)] PR #$N start" | tee -a "$LOGDIR/batch.log"
  # 半截仓库防护：上次运行若在 git commit 前被打断（如 VM 重启），会留下
  # 有 .git 但无 HEAD 的 repo，驱动的 else 分支会直接失败。先清掉它，
  # 让驱动走重建分支（tarball 若完好会被复用，只重做解压+建仓）。
  if [ -d "$WORK/repo/.git" ] && ! git -C "$WORK/repo" rev-parse --verify -q HEAD >/dev/null 2>&1; then
    echo "[$(date +%H:%M:%S)] PR #$N stale half-built repo, removing" | tee -a "$LOGDIR/batch.log"
    rm -rf "$WORK/repo" "$WORK/extract"
  fi
  # 已有 report.json + review.json（上次跑完但没判分）时直接判分，不重跑。
  if [ -f "$WORK/report.json" ] && [ -f "$WORK/review.json" ]; then
    echo "[$(date +%H:%M:%S)] PR #$N has prior review, judging only" | tee -a "$LOGDIR/batch.log"
    rc=0
  else
    python3 benchmark/qodo/run_one_pr.py "$N" --provider suoxie --model gpt-6.1-terra > "$LOGDIR/cal-$N.run.log" 2>&1
    rc=$?
  fi
  if [ $rc -ne 0 ]; then
    if [ -f "$WORK/report.json" ]; then
      echo "[$(date +%H:%M:%S)] PR #$N run failed rc=$rc, retrying reviewer only" | tee -a "$LOGDIR/batch.log"
      python3 benchmark/qodo/run_one_pr.py "$N" --provider suoxie --model gpt-6.1-terra --retry-reviewer > "$LOGDIR/cal-$N.run2.log" 2>&1
    else
      echo "[$(date +%H:%M:%S)] PR #$N run failed rc=$rc, retrying full run" | tee -a "$LOGDIR/batch.log"
      python3 benchmark/qodo/run_one_pr.py "$N" --provider suoxie --model gpt-6.1-terra > "$LOGDIR/cal-$N.run2.log" 2>&1
    fi
    rc=$?
  fi
  if [ $rc -ne 0 ]; then
    echo "| $N | - | - | - | - | - | - | - | - | - | FAILED run rc=$rc |" >> "$PROGRESS"
    echo "[$(date +%H:%M:%S)] PR #$N FAILED, continuing" | tee -a "$LOGDIR/batch.log"
    continue
  fi
  python3 benchmark/qodo/judge_pilot.py --pr "$N" --provider suoxie --model gpt-6.1-terra > "$LOGDIR/cal-$N.judge.log" 2>&1
  jrc=$?
  if [ $jrc -ne 0 ]; then
    echo "[$(date +%H:%M:%S)] PR #$N judge failed rc=$jrc, retrying once" | tee -a "$LOGDIR/batch.log"
    python3 benchmark/qodo/judge_pilot.py --pr "$N" --provider suoxie --model gpt-6.1-terra > "$LOGDIR/cal-$N.judge2.log" 2>&1
    jrc=$?
  fi
  python3 - "$N" "$jrc" <<'PYEOF' >> "$PROGRESS"
import json, sys
n, jrc = sys.argv[1], sys.argv[2]
work = f"benchmark/qodo/runs/cal-{n}"
def fmt(x):
    if x is None:
        return "-"
    return f"{x:.2f}" if isinstance(x, float) else str(x)
try:
    meta = json.load(open(f"{work}/meta.json"))
    gt, risk, review_s = meta.get("gt_count"), meta.get("risk_verdicts"), meta.get("review_s")
except Exception:
    gt, risk, review_s = "-", "-", "-"
if jrc == "0":
    try:
        res = json.load(open("benchmark/qodo/pilot_results.json"))["prs"][f"cal-{n}"]
        tp, fp, fn = res["tp"], res["fp"], res["fn"]
        p, r, f1 = fmt(res.get("precision")), fmt(res.get("recall")), fmt(res.get("f1"))
        status = "done"
    except Exception as e:
        tp, fp, fn, p, r, f1 = "-", "-", "-", "-", "-", "-"
        status = f"judge record missing ({e})"
else:
    tp, fp, fn, p, r, f1 = "-", "-", "-", "-", "-", "-"
    status = f"judge FAILED rc={jrc}"
print(f"| {n} | {gt} | {risk} | {tp} | {fp} | {fn} | {p} | {r} | {f1} | {review_s} | {status} |")
PYEOF
  echo "[$(date +%H:%M:%S)] PR #$N done" | tee -a "$LOGDIR/batch.log"
done
echo "[$(date +%H:%M:%S)] BATCH DONE" | tee -a "$LOGDIR/batch.log"
python3 -c "
import json
d = json.load(open('benchmark/qodo/pilot_results.json'))
print('TOTAL:', json.dumps(d.get('total'), ensure_ascii=False))
print('PRS SCORED:', sorted(d.get('prs', {}).keys()))
" | tee -a "$LOGDIR/batch.log"
