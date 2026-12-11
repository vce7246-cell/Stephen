"""Print only safe WeCom API result codes for local integration diagnosis."""

import argparse
import ipaddress
import json
import re
import urllib.parse
import urllib.request

from runtime.conversation.wecom import WeComConfig
from runtime.conversation.wecom_api import _NoRedirect


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--send-probe", action="store_true")
    parser.add_argument("--direct", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--wecom-startup-config", action="store_true",
                        help="use the current Windows user's encrypted WeCom configuration")
    args = parser.parse_args(argv)
    if args.wecom_startup_config:
        from runtime.conversation.wecom_dev import local_wecom_startup_config
        from runtime.release.runner_startup import StartupConfigError
        try:
            config = local_wecom_startup_config()
        except StartupConfigError as exc:
            print("WeCom startup config:", str(exc))
            return
    else:
        config = WeComConfig.from_environment()
    query = urllib.parse.urlencode({"corpid": config.corp_id,
                                    "corpsecret": config.corp_secret})
    request = urllib.request.Request(
        "https://qyapi.weixin.qq.com/cgi-bin/gettoken?" + query)
    # Match the live listener's direct route, even when the machine has a proxy.
    opener = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            data = json.load(response)
        code = data.get("errcode") if isinstance(data, dict) else None
        print("WeCom gettoken errcode:", code if type(code) is int else "invalid_response")
    except Exception:
        # urllib exceptions may contain the credential-bearing URL.
        print("WeCom gettoken transport_failed")
        return
    if not args.send_probe or code != 0:
        return
    if len(config.sender_users) != 1:
        print("WeCom send probe requires one mapped recipient")
        return
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        print("WeCom gettoken invalid_response")
        return
    body = json.dumps({"touser": next(iter(config.sender_users)), "msgtype": "text",
                       "agentid": config.agent_id,
                       "text": {"content": "联调出站测试，请忽略此消息。"}, "safe": 0},
                      ensure_ascii=False).encode("utf-8")
    send = urllib.request.Request(
        "https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token="
        + urllib.parse.quote(token, safe=""), data=body,
        headers={"Content-Type": "application/json"})
    try:
        with opener.open(send, timeout=10) as response:
            result = json.load(response)
        code = result.get("errcode") if isinstance(result, dict) else None
        print("WeCom send errcode:", code if type(code) is int else "invalid_response")
        if code == 60020 and isinstance(result.get("errmsg"), str):
            match = re.search(r"from ip:\s*([0-9.]+)", result["errmsg"], re.I)
            if match:
                try:
                    print("WeCom reported source IP:", ipaddress.IPv4Address(match.group(1)))
                except ipaddress.AddressValueError:
                    pass
        print("WeCom invaliduser present:",
              bool(result.get("invaliduser")) if isinstance(result, dict) else "invalid_response")
    except Exception:
        # The access token is in the URL; never print the exception.
        print("WeCom send transport_failed")


if __name__ == "__main__":
    main()
