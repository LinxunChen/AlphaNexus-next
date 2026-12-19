"""Read-only interpretation of the original transport result and any late reply."""

import re
from datetime import datetime


def receipt_view(status, receipt, attempts, *, channel_result=None, as_of=None):
    original = receipt if isinstance(receipt, dict) else {}
    reply = original
    late = original.get('late_response')
    if (status == 'ambiguous' and isinstance(late, dict) and type(attempts) is int and attempts > 0
            and type(late.get('attempt')) is int and late['attempt'] == attempts
            and valid_serial(late.get('serial')) and late.get('acceptance') == 'accepted'):
        if as_of is None:
            reply = late
        else:
            try:
                if datetime.fromisoformat(late['send_finished_at']) <= as_of:
                    reply = late
            except (KeyError, TypeError, ValueError):
                pass  # Old format without a usable completion time cannot establish a past result.
    acceptance = reply.get('acceptance', {'accepted': 'accepted', 'failed': 'rejected', 'pending': 'not_sent'}.get(status, 'unknown'))
    channel = channel_result or reply.get('channel_status', 'unknown')
    human = original.get('human_receipt', 'unverified')
    serial = reply.get('serial') if valid_serial(reply.get('serial')) else None
    stage = original.get('stage')
    stage_label = {
        'connect_or_tls': '建立 HTTPS 连接时',
        'write_request': '写入请求时',
        'wait_response_headers': '请求已写出，等待服务响应时',
        'read_response_body': '读取响应正文时',
        'request_or_headers': '取得 HTTP 响应头前',
    }.get(stage or '', '发送时')
    text = {'accepted': 'PushPlus 已受理', 'rejected': 'PushPlus 未受理',
            'not_sent': '待发送'}.get(acceptance, 'PushPlus 受理待确认')
    if reply is not original:
        text += '（同次发送的迟到回执）'
    elif original.get('reason') in {'credential_not_configured', 'credential_reference_unavailable'}:
        text = '发送凭据不可用'
    if status == 'ambiguous' and acceptance == 'unknown':
        not_started = original.get('request_state') == 'not_started'
        if not_started:
            text = 'HTTPS 连接未建立，消息尚未提交'
        if original.get('reason') == 'timeout':
            elapsed = original.get('elapsed_ms')
            duration = f'（耗时 {elapsed / 1000:.1f} 秒）' if type(elapsed) is int else ''
            text += f' · {stage_label}超时{duration}'
        if not serial and not not_started:
            text += ' · 缺少流水号，可在 PushPlus 官网核对原请求'
    channel_text = {'pending': '渠道待投递', 'sending': '渠道投递中', 'sent': '渠道已发送',
                    'failed': '渠道投递失败'}.get(channel, '渠道结果未知')
    text += ' · ' + channel_text + (' · 用户已确认收到' if human == 'confirmed' else ' · 用户收悉未核验')
    return {'acceptance': acceptance, 'channel_status': channel, 'human_receipt': human,
            'serial': serial, 'late_reply': reply is not original, 'summary': text}


def valid_serial(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value) is not None
