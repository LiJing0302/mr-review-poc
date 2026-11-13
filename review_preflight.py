"""Low-cost, run-local environment observations; never infer test coverage."""
from pathlib import Path


def inspect(root, head, graph_available, backend):
    root = Path(root)
    configs = ('package.json', 'jest.config.js', 'jest.config.ts', 'vitest.config.ts',
               'pytest.ini', 'pyproject.toml', 'Makefile')
    present = [name for name in configs if (root / name).is_file()]
    return {
        'snapshot': head,
        'graph': {'status':'available' if graph_available else 'unavailable',
                  'backend':backend, 'limitation':'索引可用不代表覆盖全部代码关系。'},
        'dependencies': {'node_modules':'available' if (root/'node_modules').is_dir() else 'unavailable',
                         'limitation':'目录存在不代表依赖完整或测试可以运行。'},
        'test_configuration': {'status':'available' if present else 'unknown', 'observed_files':present,
                               'limitation':'仅检查常见配置名称；未检测到不代表没有测试。'},
        'tests_executed': False,
    }
