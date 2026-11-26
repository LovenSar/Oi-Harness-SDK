from __future__ import annotations
import io
import re
from html.parser import HTMLParser
from .util import AppError

class TextHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip=0;self.parts=[];self.title=[];self.in_title=False
    def handle_starttag(self,tag,attrs):
        if tag in {"script","style","noscript","svg"}:self.skip+=1
        if tag=="title":self.in_title=True
        if not self.skip and tag in {"p","br","div","h1","h2","h3","h4","li","tr","pre","section"}:self.parts.append("\n")
    def handle_endtag(self,tag):
        if tag in {"script","style","noscript","svg"} and self.skip:self.skip-=1
        if tag=="title":self.in_title=False
        if not self.skip and tag in {"p","div","li","tr","h1","h2","h3","pre"}:self.parts.append("\n")
    def handle_data(self,data):
        if self.in_title:self.title.append(data)
        if not self.skip:self.parts.append(data)
    def text(self):
        lines=[re.sub(r"[ \t]+"," ",s).strip() for s in "".join(self.parts).splitlines()]
        return "\n".join(s for s in lines if s)


def extract_document(raw: bytes,name: str,media: str = "") -> tuple[str,str]:
    if len(raw)>8*1024*1024:raise AppError("单份上传限8MB")
    if name.lower().endswith(".pdf") or media.lower().startswith("application/pdf") or raw.startswith(b"%PDF"):
        try:from pypdf import PdfReader
        except ImportError:raise AppError("PDF 文本支持尚未安装。运行 python -m pip install -r requirements-optional.txt；扫描页可安装后通过研究控制台的PDF页图工具读取；不执行OCR。")
        try:
            reader=PdfReader(io.BytesIO(raw))
            if reader.is_encrypted:raise AppError("不导入加密 PDF")
            if len(reader.pages)>1000:raise AppError("PDF 超过1000页限制")
            pages=[];total=0;first_text=0
            for i,page in enumerate(reader.pages,1):
                extracted=page.extract_text() or ""
                pages.append(f"[PDF page {i}]\n"+extracted)
                total+=len(pages[-1])
                if i<=3:first_text+=len(extracted)
                if total>2_000_000:raise AppError("提取文本超过200万字符")
            text="\n\n".join(pages)
            if first_text<20:
                # This is a warning, not a proof that later pages contain no text.
                text="[提取警告：开头页缺少可读文本；图表和扫描内容未经检查。]\n"+text
            return name,text
        except AppError:raise
        except Exception as exc:raise AppError(f"PDF 文本提取失败: {type(exc).__name__}") from exc
    if b"\x00" in raw[:1000] and not raw.startswith((b"\xff\xfe",b"\xfe\xff")):
        raise AppError("只支持文本、HTML、JSON、源码或可提取文本的 PDF")
    encoding="utf-16" if raw.startswith((b"\xff\xfe",b"\xfe\xff")) else "utf-8-sig"
    try:text=raw.decode(encoding)
    except UnicodeDecodeError:
        try:text=raw.decode("gb18030")
        except UnicodeDecodeError:raise AppError("文本编码无法识别，请转为 UTF-8")
    title=name
    if "html" in media.lower() or name.lower().endswith((".html",".htm")) or re.search(r"(?is)^\s*(?:<!doctype html|<html)",text):
        parser=TextHTML();parser.feed(text)
        title="".join(parser.title).strip() or name
        text=parser.text()
    # Bound line length so every stored line is addressable by read_source.
    lines=[]
    for line in text.replace("\r\n","\n").replace("\r","\n").split("\n"):
        lines.extend(line[i:i+1200] for i in range(0,len(line),1200)) if line else lines.append("")
    text="\n".join(lines).strip()
    if not text:raise AppError("没有提取到文本；不执行 OCR 或 JavaScript")
    if len(text)>2_000_000:raise AppError("提取文本超过200万字符")
    return title[:300],text
