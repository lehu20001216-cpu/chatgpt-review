import re

p = r"C:\Users\ASUS\.skills-manager\skills\chatgpt-review\scripts\browser_relay.py"
with open(p, "r", encoding="utf-8") as f:
    text = f.read()

# 替换 send_prompt 中的 fill 和 click 逻辑，全面升级为通过 VOM ref 动态定位输入框与发送按钮
old_block_pat = r'(# Input text using bsk fill to comply with BSK 0\.4\.x DOM ownership rules.*?send_res = "CLICKED" if click_res\.returncode == 0 else "NO_SEND_ACTION")'

new_block = '''# BSK 0.4.x Reliable DOM interaction via dynamic VOM refs
        self._run_bsk("cooperate", "--session", session_id, "wait", "--timeout-ms", "1000", timeout=5)
        sync_res = self._run_bsk("cooperate", "--session", session_id, "sync", "--policy", "target", "--json", timeout=12)
        if sync_res.returncode != 0:
            raise NotSentError(f"cooperate sync failed before prompt fill: {sync_res.stderr.strip() or sync_res.stdout.strip()}")
        
        sync_json = json.loads(sync_res.stdout)
        ctx_id = sync_json.get("context_id")
        obs_text = sync_json.get("observation", {}).get("text", "")

        # 动态解析输入框的 ref
        input_ref = None
        for line in obs_text.splitlines():
            if "textbox" in line.lower() and ("chatgpt" in line.lower() or "询问" in line or "ask" in line or "输入" in line):
                m = re.search(r'(@e\d+)', line)
                if m:
                    input_ref = m.group(1)
                    break
        if not input_ref:
            # 宽泛匹配任何 textbox
            for line in obs_text.splitlines():
                if "textbox" in line.lower():
                    m = re.search(r'(@e\d+)', line)
                    if m:
                        input_ref = m.group(1)
                        break

        if not input_ref:
            input_ref = "div[contenteditable='true']"

        fill_cmd = ["fill", input_ref, "--session", session_id, "--value", message]
        if ctx_id:
            fill_cmd.extend(["--context", str(ctx_id)])
        
        fill_res = self._run_bsk(*fill_cmd, timeout=30)
        if fill_res.returncode != 0:
            raise NotSentError(f"Prompt injection via bsk fill failed: {fill_res.stderr.strip() or fill_res.stdout.strip()}")

        time.sleep(0.5)

        if expected_url:
            current_url = self.get_current_url(session_id)
            if not match_conversation_url(expected_url, current_url):
                raise ConversationMismatchError(
                    f"TOCTOU violation: URL changed before clicking send from '{expected_url}' to '{current_url}'"
                )

        if expected_model or expected_thinking:
            m_check = self.check_model_and_thinking(
                session_id, expected_model=expected_model, expected_thinking=expected_thinking
            )
            if not m_check.get("verified"):
                raise ConversationMismatchError(
                    f"TOCTOU violation: Model or thinking mode mismatch before send: {m_check.get('reason')}"
                )

        # 动态定位发送按钮的 ref
        sync_click = self._run_bsk("cooperate", "--session", session_id, "sync", "--policy", "target", "--json", timeout=12)
        click_ref = None
        ctx_click = None
        if sync_click.returncode == 0:
            try:
                click_json = json.loads(sync_click.stdout)
                ctx_click = click_json.get("context_id")
                click_obs_text = click_json.get("observation", {}).get("text", "")
                for line in click_obs_text.splitlines():
                    if "button" in line.lower() and ("发送" in line or "send" in line.lower()):
                        m = re.search(r'(@e\d+)', line)
                        if m:
                            click_ref = m.group(1)
                            break
            except Exception:
                pass

        if not click_ref:
            click_ref = "button[data-testid='send-button'], button[aria-label='发送'], button[aria-label='发送提示词'], button[type='submit']"

        click_cmd = ["click", click_ref, "--session", session_id]
        if ctx_click:
            click_cmd.extend(["--context", str(ctx_click)])

        self._send_clicked = True
        click_res = self._run_bsk(*click_cmd, timeout=15)
        send_res = "CLICKED" if click_res.returncode == 0 else "NO_SEND_ACTION"'''

new_text, count = re.subn(old_block_pat, new_block, text, flags=re.DOTALL)
if count == 1:
    with open(p, "w", encoding="utf-8") as f:
        f.write(new_text)
    print("REPLACE VOM LOGIC SUCCESSFUL!")
else:
    print("FAILED TO REPLACE, count =", count)
