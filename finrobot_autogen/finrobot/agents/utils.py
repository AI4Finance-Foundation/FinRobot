import re
from .prompts import order_template


def instruction_trigger(sender):
    # Check if the last message contains the path to the instruction text file
    return "instruction & resources saved to" in sender.last_message()["content"]


def instruction_message(recipient, messages, sender, config):
    # Extract the paths to the instruction text files from the last message. There is
    # one per line when the replies of parallel tool calls are joined together.
    full_order = recipient.chat_messages_for_summary(sender)[-1]["content"]
    txt_paths = re.findall(r"instruction & resources saved to(.*)", full_order)
    instructions = []
    for txt_path in dict.fromkeys(path.strip() for path in txt_paths):
        with open(txt_path, "r") as f:
            instructions.append(f.read())
    return "\n\n".join(instructions) + "\n\nReply TERMINATE at the end of your response."


def order_trigger(sender, name, pattern):
    # print(pattern)
    # print(sender.name)
    return sender.name == name and pattern in sender.last_message()["content"]


def order_message(pattern, recipient, messages, sender, config):
    full_order = recipient.chat_messages_for_summary(sender)[-1]["content"]
    pattern = rf"\[{pattern}\](?::)?\s*(.+?)(?=\n\[|$)"
    match = re.search(pattern, full_order, re.DOTALL)
    if match:
        order = match.group(1).strip()
    else:
        order = full_order
    return order_template.format(order=order)
