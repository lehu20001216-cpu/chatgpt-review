with open(r'D:\2\dev\revideo\handoffs\revideo-smart-workflow\logs\full_main_reply.txt', encoding='utf-8') as f:
    text = f.read()

target = '"decision": "PLAN_READY"'
idx = text.rfind(target)
if idx != -1:
    block_start = text.rfind('{', 0, idx)
    curly = 0
    end = block_start
    for i in range(block_start, len(text)):
        if text[i] == '{':
            curly += 1
        elif text[i] == '}':
            curly -= 1
            if curly == 0:
                end = i + 1
                break
    actual_json = text[block_start:end]
    print("ACTUAL EXTRACTED JSON LENGTH:", len(actual_json))
    
    plan_intro_idx = text.rfind('制定落地计划')
    prefix = text[plan_intro_idx:block_start] if plan_intro_idx != -1 else text[max(0, block_start-2000):block_start]
    
    with open(r'D:\2\dev\revideo\handoffs\revideo-smart-workflow\logs\round-1-response.md', 'w', encoding='utf-8') as out:
        out.write(prefix + "\n\n```json:chatgpt-review\n" + actual_json + "\n```\n")
    print("SUCCESSFULLY saved round-1-response.md!")
else:
    print("PLAN_READY target string not found")
