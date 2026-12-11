"""Local routing hints only; control actions still require the existing business approval."""
import re

_ACTION = (r'切换|切回|切到|进入|退出|创建|新建|新增|添加|加任务|移除|删除|撤回|撤销|'
           r'执行|启动|运行|开始|暂停|恢复|终止|完成|取消|确认|批准|授权|设置|设为|改成|'
           r'调整|修改|定为|记录|记一条|登记|提交|上传|核验|核对|驳回|退回|处理|记住')
_SUBJECT = r'目标|任务|项目|委派|交接|回执|产物|证据|记忆|偏好|决定|依据|模式|Codex|Claude|\btask\b'
_QUERY = r'查看|查询|查一下|看看|列|哪些|多少|清单|列表|状态|进展|进度|详情|情况|怎么样|如何|还差|下一步|记得|记住了|依据|回执|在哪|由谁|有没有'


def discussion_request(text):
    """Discussion is not an action; a compound imperative remains a control request."""
    if not re.search(r'聊聊|讨论|解释|分析|比较|区别|用法|原理|概念|什么是|设计|思路|建议|优先|为什么|为何|如何|怎么|应该|能否|是否|了解',text):
        return False
    # "这个目标如何？" asks for its state; "解释目标如何创建" discusses the operation.
    explanation = re.search(r'聊聊|讨论|解释|分析|比较|区别|用法|原理|概念|什么是|设计|思路|建议|优先|为什么|为何|怎么理解|(?:如何|怎么)(?:创建|执行|切换|安排|确认)',text)
    if not explanation and re.search(_QUERY,text):
        return False
    # Do not hide a second action behind an explanatory first clause.
    imperative = (r'(?:^|[，,。；;]|然后|并且|同时|并)(?:再|先|请|帮我|替我|麻烦|现在|接下来|马上|直接)*'
                  r'(?:' + _ACTION + r'|查|搜索|读取|发送|安排|提醒|联网)')
    return re.search(imperative,text) is None


def control_request(text):
    if discussion_request(text):
        return False
    if re.search(_ACTION,text) or re.search(r'\b(?:ask|create|execute|run|start|switch|pause|resume|delete)\b',text,re.I):
        return True
    # A scoped status/list/reference query is meaningful; an object name alone is not.
    return bool(re.search(_SUBJECT,text,re.I) and re.search(
        _QUERY+r'|证据材料|复查结果|(?<![0-9a-f])[0-9a-f]{8}(?![0-9a-f])',text,re.I))
