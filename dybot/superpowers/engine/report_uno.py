"""由支持 python3-uno 的解释器运行，刷新交付副本后导出 PDF。"""
import sys
import time
from pathlib import Path
from xml.dom import minidom
from zipfile import ZipFile


def normalize_saved_word(path):
    """UNO 无需安装 python-docx；目录刷新后再次统一实际交付文件的格式。"""
    namespace = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'

    def child(document, parent, name):
        for node in parent.childNodes:
            if node.nodeType == node.ELEMENT_NODE and node.namespaceURI == namespace and node.localName == name:
                return node
        node = document.createElementNS(namespace, 'w:' + name)
        # 段落与文本属性须在内容之前；属性内部保留原模板顺序。
        if name in ('pPr', 'rPr') and parent.localName in ('p', 'r'):
            parent.insertBefore(node, parent.firstChild)
        elif name == 'pPr' and parent.localName == 'style':
            run_properties = next((n for n in parent.childNodes if n.nodeType == n.ELEMENT_NODE
                                   and n.localName == 'rPr'), None)
            parent.insertBefore(node, run_properties)
        else:
            parent.appendChild(node)
        return node

    with ZipFile(path) as archive:
        parts = [(info, archive.read(info.filename)) for info in archive.infolist()]
    with ZipFile(path, 'w') as archive:
        for info, content in parts:
            if (info.filename in ('word/document.xml', 'word/styles.xml')
                    or info.filename.startswith(('word/header', 'word/footer')) and info.filename.endswith('.xml')):
                upper = content.upper()
                if b'<!DOCTYPE' in upper or b'<!ENTITY' in upper:
                    raise ValueError('Word XML 不允许包含 DTD/ENTITY 声明')
                document = minidom.parseString(content)
                for run in (list(document.getElementsByTagNameNS(namespace, 'r'))
                            + list(document.getElementsByTagNameNS(namespace, 'style'))):
                    child(document, run, 'rPr')
                for properties in list(document.getElementsByTagNameNS(namespace, 'rPr')):
                    fonts = child(document, properties, 'rFonts')
                    for name in list(fonts.attributes.keys()):
                        if 'theme' in name.lower():
                            fonts.removeAttribute(name)
                    for name, value in [('ascii', 'Microsoft YaHei'), ('hAnsi', 'Microsoft YaHei'),
                                        ('cs', 'Microsoft YaHei'), ('eastAsia', '微软雅黑')]:
                        fonts.setAttributeNS(namespace, 'w:' + name, value)
                for paragraph in (list(document.getElementsByTagNameNS(namespace, 'p'))
                                  + list(document.getElementsByTagNameNS(namespace, 'style'))):
                    properties = child(document, paragraph, 'pPr')
                    spacing = child(document, properties, 'spacing')
                    spacing.setAttributeNS(namespace, 'w:line', '360')
                    spacing.setAttributeNS(namespace, 'w:lineRule', 'auto')
                    texts = paragraph.getElementsByTagNameNS(namespace, 't')
                    if ''.join(t.firstChild.data for t in texts if t.firstChild).strip() == '目录':
                        child(document, properties, 'jc').setAttributeNS(namespace, 'w:val', 'center')
                        indent = child(document, properties, 'ind')
                        for name in ('left', 'right', 'firstLine'):
                            indent.setAttributeNS(namespace, 'w:' + name, '0')
                        child(document, properties, 'keepNext').setAttributeNS(namespace, 'w:val', '1')
                content = document.toxml(encoding='UTF-8')
            archive.writestr(info, content)


def main():
    import uno
    from com.sun.star.beans import PropertyValue
    pipe, word_path, pdf_path = sys.argv[1:]
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext('com.sun.star.bridge.UnoUrlResolver', local)
    deadline = time.monotonic() + 30
    while True:
        try:
            context = resolver.resolve(f'uno:pipe,name={pipe};urp;StarOffice.ComponentContext')
            break
        except Exception:
            if time.monotonic() >= deadline:
                raise RuntimeError('LibreOffice 无界面服务未就绪')
            time.sleep(0.2)
    desktop = context.ServiceManager.createInstanceWithContext('com.sun.star.frame.Desktop', context)

    def properties(**values):
        return tuple(PropertyValue(Name=name, Value=value) for name, value in values.items())

    doc = desktop.loadComponentFromURL(Path(word_path).as_uri(), '_blank', 0,
                                      properties(Hidden=True, UpdateDocMode=3, ReadOnly=False))
    if doc is None:
        raise RuntimeError('无法打开 Word 交付副本')
    try:
        doc.refresh()
        for index in range(doc.DocumentIndexes.Count):
            doc.DocumentIndexes.getByIndex(index).update()
        doc.calculateAll() if hasattr(doc, 'calculateAll') else None
        doc.storeAsURL(Path(word_path).as_uri(), properties(FilterName='Office Open XML Text', Overwrite=True))
        doc.close(True)
        doc = None
        normalize_saved_word(word_path)
        # PDF 直接读取已刷新、已统一字体及行距的同名 Word，避免两份交付内容漂移。
        doc = desktop.loadComponentFromURL(Path(word_path).as_uri(), '_blank', 0,
                                          properties(Hidden=True, UpdateDocMode=0, ReadOnly=True))
        if doc is None:
            raise RuntimeError('无法重新打开刷新后的 Word 交付副本')
        doc.storeToURL(Path(pdf_path).as_uri(), properties(FilterName='writer_pdf_Export', Overwrite=True))
    finally:
        if doc is not None:
            doc.close(True)
        desktop.terminate()


if __name__ == '__main__':
    main()
