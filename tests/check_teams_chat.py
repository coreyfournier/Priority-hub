"""Teams chat messages keep what Teams shows besides the typed text: inline images, quoted replies, forwarded
messages, cards and shared files. A message that is only an attachment or an image is still a message (it used to
come out empty and be left out)."""
import json

from notesearch.collect.graph import chat_text


def check(msg, want, what):
    got = chat_text(msg)
    assert got == want, f"{what}: {got!r} != {want!r}"
    print("ok:", what)


html = lambda content, atts=(): {"body": {"contentType": "html", "content": content}, "attachments": list(atts)}

check(html("<p>Looks good</p>"), "Looks good", "plain text")
check(html('<p>see this</p><img src="https://graph.microsoft.com/v1.0/chats/x/messages/y/hostedContents/z/$value">'),
      "see this [image]", "an inline image is marked")
check(html('<img src="https://graph.microsoft.com/v1.0/chats/x/messages/y/hostedContents/z/$value">'),
      "[image]", "a message that is only an image is kept")
quote = {"id": "q", "contentType": "messageReference",
         "content": json.dumps({"messagePreview": "Can we ship Friday?", "messageSender": {"user": {"displayName": "Sam Rivera"}}})}
check(html('<attachment id="q"></attachment><p>Yes, agreed</p>', [quote]), "> Sam Rivera: Can we ship Friday?\nYes, agreed",
      "a reply shows what it quotes, then the new text")
fwd = {"id": "f", "contentType": "forwardedMessageReference",
       "content": json.dumps({"originalMessageContent": "<p>The vendor moved the cutover to 12/15.</p>",
                              "originalMessageContext": {"sender": {"user": {"displayName": "Dana Wu"}}}})}
check(html('<attachment id="f"></attachment>', [fwd]), "[forwarded from Dana Wu] The vendor moved the cutover to 12/15.",
      "a forwarded message keeps its original text")
card = {"id": "c", "contentType": "application/vnd.microsoft.card.adaptive", "content": json.dumps({
    "type": "AdaptiveCard", "body": [
        {"type": "TextBlock", "text": "Nightly report"},
        {"type": "FactSet", "facts": [{"title": "Approval rate", "value": "91%"}, {"title": "Failures", "value": "3"}]},
        {"type": "Table", "rows": [{"type": "TableRow", "cells": [{"type": "TableCell", "items": [{"type": "TextBlock", "text": "East"}]},
                                                                   {"type": "TableCell", "items": [{"type": "TextBlock", "text": "12"}]}]}]}],
    "actions": [{"type": "Action.OpenUrl", "title": "Open", "url": "https://example.com"}]})}
check(html('<attachment id="c"></attachment>', [card]), "Nightly report\nApproval rate: 91%\nFailures: 3\nEast | 12",
      "a card's text, facts and table rows (not its buttons)")
file = {"id": "d", "contentType": "reference", "name": "plan.docx", "contentUrl": "https://example.sharepoint.com/plan.docx"}
check(html('<p>Draft attached</p><attachment id="d"></attachment>', [file]), "Draft attached\n[file: plan.docx]",
      "a shared file is named")
check(html("<p>Text only</p>", [file]), "Text only\n[file: plan.docx]", "an attachment not placed in the text goes after it")
check({"body": {"contentType": "text", "content": "plain body"}}, "plain body", "a text body")
check(html(""), "", "an empty message is still empty")
print("all good")
