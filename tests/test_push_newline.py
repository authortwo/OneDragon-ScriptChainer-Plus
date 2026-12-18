"""钉钉 Markdown 换行渲染测试。

钉钉机器人以 markdown 消息推送，单个换行会被渲染成软换行（视觉上挤成一段），
因此推送内容需要在行尾补两个空格作为硬换行。这里只测纯函数，不发真实请求。
"""

import unittest

from one_dragon.base.push.channel.dingding import _markdown_body


class TestDingMarkdownBody(unittest.TestCase):

    def test_each_line_gets_hard_break(self):
        result = _markdown_body('第一行\n第二行\n第三行')
        self.assertEqual(result, '第一行  \n第二行  \n第三行  ')

    def test_blank_line_kept_as_paragraph_gap(self):
        result = _markdown_body('标题\n\n正文')
        self.assertEqual(result, '标题  \n\n正文  ')

    def test_existing_trailing_spaces_not_stacked(self):
        result = _markdown_body('已有空格  \n下一行')
        self.assertEqual(result, '已有空格  \n下一行  ')

    def test_empty_content(self):
        self.assertEqual(_markdown_body(''), '')


if __name__ == '__main__':
    unittest.main()
