"""Read historical Pi event logs without pretending they prove enforcement coverage."""
import argparse
import json
from pathlib import Path


def replay(path):
    counts = {'turn_starts': 0, 'tool_calls': 0, 'tool_results': 0}
    usage = []
    invalid_lines = 0
    with Path(path).open(encoding='utf-8') as source:
        for line in source:
            try:
                event = json.loads(line)
            except ValueError:
                invalid_lines += 1
                continue
            if not isinstance(event, dict):
                invalid_lines += 1
                continue
            kind = event.get('type')
            if kind == 'turn_start': counts['turn_starts'] += 1
            elif kind == 'tool_execution_start': counts['tool_calls'] += 1
            elif kind == 'tool_execution_end': counts['tool_results'] += 1
            elif kind == 'message_end':
                message = event.get('message')
                if isinstance(message, dict) and message.get('role') == 'assistant':
                    usage.append(message.get('usage'))
    # Null means the provider did not supply a complete count for all messages.
    totals = {}
    for field in ('input', 'output', 'cacheRead', 'cacheWrite', 'reasoning', 'totalTokens'):
        values = [item.get(field) if isinstance(item, dict) else None for item in usage]
        totals[field] = sum(values) if values and all(type(v) is int and v >= 0 for v in values) else None
    return {'file': str(path), **counts, 'assistant_messages': len(usage),
            'usage': totals, 'invalid_lines': invalid_lines,
            'limitations': ['turn_start 是历史轨迹中的轮次，不能证明供应商实际请求或重试次数。',
                            '未记录的调用和供应商计费无法由回放推断；不能单凭回放启用硬限制。']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('events', nargs='+', type=Path)
    args = parser.parse_args()
    print(json.dumps({'mode': 'historical_replay', 'sessions': [replay(path) for path in args.events]},
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
