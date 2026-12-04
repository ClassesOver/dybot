"""测试从已归档定义构造历史底稿，不给运行时增加重建旧模板的回退。"""
from openpyxl import Workbook


def historical_workbook(template):
    book = Workbook()
    book.active.title = '调研清单'
    for row in template['layout']['rows']:
        book.active.append(row)
    for col, value in enumerate(template['layout']['headers'], 1):
        book.active.cell(template['layout']['header_row'], col, value)
    if '调研问题编号' in template['layout']['headers']:
        col = template['layout']['headers'].index('调研问题编号') + 1
        for question in template['questions']:
            book.active.cell(question['row'], col, question['question_id'])
    for page in template['attachments']:
        book.create_sheet(page['name']).append(page['headers'])
    return book
