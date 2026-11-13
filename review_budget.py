"""Run-local shadow metering; no claim that provider requests are blocked."""
import threading
import time
from runtime import write_json


def validate_config(config):
    if config is None: return {}
    if not isinstance(config,dict) or set(config)-{'planner','worker','global'}:
        raise ValueError('invalid shadow budget scopes')
    result={}
    for scope, limits in config.items():
        if not isinstance(limits,dict) or set(limits)-{'model_requests','tool_calls','tool_output_bytes','elapsed_seconds'}:
            raise ValueError('invalid shadow budget dimensions')
        for name,value in limits.items():
            if type(value) is not int or not 1 <= value <= 1000000000:
                raise ValueError('shadow budget limits must be positive integers')
        result[scope]=dict(limits)
    return result


class ShadowBudget:
    def __init__(self, path, config=None):
        self.path = path
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.active = {}
        self.config=validate_config(config)
        self.data = {'mode':'shadow', 'enforcement':'not_enabled', 'config':self.config, 'agents':{}, 'alerts':[],
                     'totals':{'model_requests':0,'tool_calls':0,'tool_output_bytes':0},
                     'limitations':['观察覆盖尚未验证，计数为已观察到的事件；未观察到不代表没有发生。',
                                    '耗时阈值按观察周期更新，不会中断运行。',
                                    '供应商重试和计费需要另行核对；遥测和本地故障记录同时失败时无法计数。']}
        self._save()

    def _save(self):
        self.data['elapsed_seconds'] = round(time.monotonic()-self.started, 3)
        write_json(self.path,self.data)

    def refresh(self):
        """Publish live elapsed time and alerts without changing execution."""
        with self.lock:
            now=time.monotonic()
            def alert(scope,agent,current):
                limit=self.config.get(scope,{}).get('elapsed_seconds')
                entry={'scope':scope,'agent':agent,'dimension':'elapsed_seconds','limit':limit}
                if limit and current>=limit and entry not in self.data['alerts']:
                    self.data['alerts'].append(entry)
            alert('global',None,now-self.started)
            for agent,start in self.active.items():
                row=self.data['agents'][agent]
                observed=row.get('elapsed_seconds',0)+now-start
                row['elapsed_seconds_observed']=round(observed,3)
                alert('planner' if agent=='agent-1' else 'worker',agent,observed)
            self._save()

    def record(self, agent, event, size=0, phase='review'):
        if not isinstance(agent,str) or not agent or len(agent)>100:
            raise ValueError('invalid budget agent')
        if event not in ('model_request','tool_call','tool_output'):
            raise ValueError('invalid budget event')
        if type(size) is not int or size < 0 or size > 1000000000:
            raise ValueError('invalid budget output size')
        if phase not in ('review','format'):
            raise ValueError('invalid budget phase')
        with self.lock:
            row=self.data['agents'].setdefault(agent,{'model_requests':0,'tool_calls':0,'tool_output_bytes':0})
            field={'model_request':'model_requests','tool_call':'tool_calls','tool_output':'tool_output_bytes'}[event]
            amount=size if event=='tool_output' else 1
            row[field]+=amount; self.data['totals'][field]+=amount
            if phase == 'format' and event == 'model_request':
                row['format_requests'] = row.get('format_requests',0)+1
            scope='planner' if agent=='agent-1' else 'worker'
            for target, current in ((scope,row[field]),('global',self.data['totals'][field])):
                limit=self.config.get(target,{}).get(field)
                alert={'scope':target,'agent':None if target=='global' else agent,'dimension':field,'limit':limit}
                if limit and current>=limit and alert not in self.data['alerts']:self.data['alerts'].append(alert)
            self._save()
        return {'accepted':True,'mode':'shadow'}

    def note_telemetry_failures(self, agent, count):
        if type(count) is not int or count < 0:
            raise ValueError('invalid telemetry failure count')
        if not count: return
        with self.lock:
            row=self.data['agents'].setdefault(agent,{'model_requests':0,'tool_calls':0,'tool_output_bytes':0})
            row['telemetry_failures']=row.get('telemetry_failures',0)+count
            self._save()

    def start_agent(self, agent):
        with self.lock:
            if agent in self.active:
                raise ValueError('agent timing already started')
            self.data['agents'].setdefault(agent,{'model_requests':0,'tool_calls':0,'tool_output_bytes':0})
            self.active[agent] = time.monotonic()
            self._save()

    def finish_agent(self, agent):
        with self.lock:
            start = self.active.pop(agent, None)
            if start is None:
                raise ValueError('agent timing not started')
            row = self.data['agents'].setdefault(agent, {'model_requests':0,'tool_calls':0,'tool_output_bytes':0})
            row['elapsed_seconds'] = round(row.get('elapsed_seconds', 0) + time.monotonic() - start, 3)
            row['elapsed_seconds_observed'] = row['elapsed_seconds']
            scope = 'planner' if agent == 'agent-1' else 'worker'
            for target, current in ((scope, row['elapsed_seconds']), ('global', time.monotonic()-self.started)):
                limit = self.config.get(target, {}).get('elapsed_seconds')
                alert = {'scope':target, 'agent':None if target=='global' else agent,
                         'dimension':'elapsed_seconds', 'limit':limit}
                if limit and current >= limit and alert not in self.data['alerts']:
                    self.data['alerts'].append(alert)
            self._save()
