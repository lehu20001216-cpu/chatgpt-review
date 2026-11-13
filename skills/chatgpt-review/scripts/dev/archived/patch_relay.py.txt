import re

p = r"C:\Users\ASUS\.skills-manager\skills\chatgpt-review\scripts\browser_relay.py"
with open(p, "r", encoding="utf-8") as f:
    text = f.read()

# 替换 send_prompt 中间整段从 encoded_msg = json.dumps(message) 到 send_res 检查
old_pat = r'(\s+encoded_msg = json\.dumps\(message\).*?if send_res not in \("CLICKED", "SUBMITTED"\):)'

new_code = '''
        # Input text using bsk fill to comply with BSK 0.4.x DOM ownership rules
        sync_res = self._run_bsk("cooperate", "--session", session_id, "sync", "--policy", "target", "--settle", "--json", timeout=12)
        ctx_id = None
        if sync_res.returncode == 0:
            try:
                ctx_id = json.loads(sync_res.stdout).get("context_id")
            except Exception:
                pass

        fill_cmd = [
            "fill", "div[contenteditable='true']",
            "--session", session_id,
            "--value", message
        ]
        if ctx_id:
            fill_cmd.extend(["--context", str(ctx_id)])
        
        fill_res = self._run_bsk(*fill_cmd, timeout=30)
        if fill_res.returncode != 0:
            fill_cmd[1] = "textarea"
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

        sync_click = self._run_bsk("cooperate", "--session", session_id, "sync", "--policy", "target", "--settle", "--json", timeout=12)
        ctx_click = None
        if sync_click.returncode == 0:
            try:
                ctx_click = json.loads(sync_click.stdout).get("context_id")
            except Exception:
                pass

        click_cmd = [
            "click", "button[data-testid='send-button'], button[aria-label='发送'], button[aria-label='发送提示词'], button[type='submit']",
            "--session", session_id
        ]
        if ctx_click:
            click_cmd.extend(["--context", str(ctx_click)])
        
        self._send_clicked = True
        click_res = self._run_bsk(*click_cmd, timeout=15)
        send_res = "CLICKED" if click_res.returncode == 0 else "NO_SEND_ACTION"

        if send_res not in ("CLICKED", "SUBMITTED"):'''

new_text, count = re.subn(old_pat, new_code, text, flags=re.DOTALL)
if count == 1:
    with open(p, "w", encoding="utf-8") as f:
        f.write(new_text)
    print("PATCH SUCCESSFUL!")
else:
    print("PATCH FAILED, count =", count)
