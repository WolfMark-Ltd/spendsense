import sys

from cmarkgfm import github_flavored_markdown_to_html


markdown = sys.stdin.buffer.read().decode("utf-8")
html = github_flavored_markdown_to_html(markdown)
sys.stdout.buffer.write(html.encode("utf-8"))
