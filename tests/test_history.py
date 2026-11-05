from orcha.history import OutputBuffer


def test_tokens_do_not_displace_committed_history_and_retries_replace_live():
    buffer = OutputBuffer()
    buffer.append({"event": "history", "data": {"role": "assistant", "content": "keep"}})
    buffer.append({"event": "stream_start", "data": {}})
    for _ in range(2000):
        buffer.append({"event": "token", "data": {"text": "x"}})
    assert list(buffer)[0]["data"]["content"] == "keep"
    assert len(list(buffer)[-1]["data"]["text"]) == 2000
    buffer.append({"event": "stream_retry", "data": {}})
    assert list(buffer)[-1]["data"]["text"] == ""


def test_history_is_bounded_in_lines():
    buffer = OutputBuffer()
    for i in range(1100):
        buffer.append({"event": "history", "data": {"role": "assistant", "content": f"line {i}"}})
    assert len(list(buffer)) == 1000
    assert list(buffer)[0]["data"]["content"] == "line 100"
