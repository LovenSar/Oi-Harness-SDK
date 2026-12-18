"""Markdown and JSON rendering for the web console.

Rendered output is always HTML-escaped first; only a small, fixed set of
Markdown constructs is emitted.  Raw HTML in model output is therefore shown
as text instead of becoming markup.
"""

MARKDOWN_JS = r"""
// ---- markdown --------------------------------------------------------
function escapeHtml(text) {
  return String(text == null ? '' : text).replace(/[&<>"']/g, (ch) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[ch]));
}
function renderInline(text) {
  const codes = [];
  let s = escapeHtml(text).replace(/`([^`\n]+)`/g, (_, code) => {
    codes.push('<code>' + code + '</code>');
    return '\u0000C' + (codes.length - 1) + '\u0000';
  });
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
    '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>');
  s = s.replace(/\u0000C(\d+)\u0000/g, (_, index) => codes[Number(index)]);
  return s;
}
function splitTableRow(line) {
  let text = line.trim();
  if (text.startsWith('|')) text = text.slice(1);
  if (text.endsWith('|')) text = text.slice(0, -1);
  return text.split('|').map((cell) => cell.trim());
}
function isBlockStart(line) {
  return /^```/.test(line) || /^(#{1,6})\s+/.test(line) || /^\s*>/.test(line)
    || /^\s*([-*+]|\d+\.)\s+/.test(line)
    || /^\s*([-*_])(?:\s*\1){2,}\s*$/.test(line);
}
function renderCodeBlock(lang, text) {
  return '<div class="code-block"><div class="code-head"><span class="lang">'
        + escapeHtml(lang) + '</span><button type="button" data-copy-code>复制</button></div><pre><code>'
        + escapeHtml(text) + '</code></pre></div>';
}
function renderMarkdown(text) {
  const source = String(text == null ? '' : text).replace(/\r\n?/g, '\n');
  const lines = source.split('\n');
  const out = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) { index += 1; continue; }
    const fence = line.match(/^```([\w#+.-]*)\s*$/);
    if (fence) {
      const lang = fence[1] || 'text';
      const buffer = [];
      index += 1;
      while (index < lines.length && !/^```\s*$/.test(lines[index])) {
        buffer.push(lines[index]);
        index += 1;
      }
      if (index < lines.length) index += 1;
      out.push(renderCodeBlock(lang, buffer.join('\n')));
      continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      const level = heading[1].length;
      out.push('<h' + level + '>' + renderInline(heading[2]) + '</h' + level + '>');
      index += 1;
      continue;
    }
    if (/^\s*([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      out.push('<hr>');
      index += 1;
      continue;
    }
    if (/^\s*>/.test(line)) {
      const buffer = [];
      while (index < lines.length && /^\s*>/.test(lines[index])) {
        buffer.push(lines[index].replace(/^\s*>\s?/, ''));
        index += 1;
      }
      out.push('<blockquote>' + buffer.map(renderInline).join('<br>') + '</blockquote>');
      continue;
    }
    if (/^\s*([-*+]|\d+\.)\s+/.test(line)) {
      const ordered = /^\s*\d+\./.test(line);
      const items = [];
      while (index < lines.length) {
        const match = lines[index].match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        if (!match) break;
        let body = match[3];
        let task = '';
        const taskMatch = body.match(/^\[([ xX])\]\s+(.*)$/);
        if (taskMatch) {
          task = '<input type="checkbox" disabled'
            + (taskMatch[1].toLowerCase() === 'x' ? ' checked' : '') + '> ';
          body = taskMatch[2];
        }
        items.push({ indent: match[1].length, text: renderInline(body), task: task });
        index += 1;
      }
      let html = ordered ? '<ol>' : '<ul>';
      const base = items.length ? items[0].indent : 0;
      let current = base;
      for (const item of items) {
        if (item.indent > current) {
          html += '<ul>';
          current = item.indent;
        }
        while (item.indent < current) {
          html += '</ul>';
          current -= 2;
        }
        html += '<li' + (item.task ? ' class="task"' : '') + '>'
          + item.task + item.text + '</li>';
      }
      while (current > base) {
        html += '</ul>';
        current -= 2;
      }
      html += ordered ? '</ol>' : '</ul>';
      out.push(html);
      continue;
    }
    const next = lines[index + 1];
    if (line.includes('|') && next !== undefined
        && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(next)) {
      const header = splitTableRow(line);
      index += 2;
      const rows = [];
      while (index < lines.length && lines[index].trim() && lines[index].includes('|')) {
        rows.push(splitTableRow(lines[index]));
        index += 1;
      }
      let html = '<table><thead><tr>'
        + header.map((cell) => '<th>' + renderInline(cell) + '</th>').join('')
        + '</tr></thead><tbody>';
      for (const row of rows) {
        html += '<tr>' + row.map((cell) => '<td>' + renderInline(cell) + '</td>').join('') + '</tr>';
      }
      out.push(html + '</tbody></table>');
      continue;
    }
    const paragraph = [];
    while (index < lines.length && lines[index].trim() && !isBlockStart(lines[index])) {
      const lookahead = lines[index + 1];
      if (lines[index].includes('|') && lookahead !== undefined
          && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lookahead)) break;
      paragraph.push(lines[index]);
      index += 1;
    }
    out.push('<p>' + renderInline(paragraph.join('\n')).replace(/\n/g, '<br>') + '</p>');
  }
  return out.join('');
}
function scheduleMarkdown(node, text) {
  if (!node) return;
  node.__mdRaw = String(text == null ? '' : text);
  if (node.__mdTimer) clearTimeout(node.__mdTimer);
  node.__mdTimer = setTimeout(() => {
    node.__mdTimer = null;
    node.innerHTML = renderMarkdown(node.__mdRaw);
  }, 45);
}
function flushMarkdown(node) {
  if (!node) return;
  if (node.__mdTimer) { clearTimeout(node.__mdTimer); node.__mdTimer = null; }
  node.innerHTML = renderMarkdown(node.__mdRaw || '');
}
function highlightJson(text) {
  const escaped = String(text == null ? '' : text)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  return escaped.replace(
    /("(?:\\u[a-fA-F0-9]{4}|\\[^u]|[^\\"])*"(\s*:)?|\b(?:true|false|null)\b|-?\d+(?:\.\d*)?(?:[eE][+-]?\d+)?)/g,
    (match) => {
      let cls = 'json-num';
      if (/^"/.test(match)) cls = /:$/.test(match) ? 'json-key' : 'json-string';
      else if (/^(true|false)$/.test(match)) cls = 'json-bool';
      else if (match === 'null') cls = 'json-null';
      return '<span class="' + cls + '">' + match + '</span>';
    });
}
document.addEventListener('click', (event) => {
  const button = event.target.closest('[data-copy-code]');
  if (!button) return;
  const block = button.closest('.code-block');
  const code = block && block.querySelector('code');
  if (!code) return;
  copyText(code.textContent).then((ok) => {
    button.textContent = ok ? '已复制' : '复制失败';
    setTimeout(() => { button.textContent = '复制'; }, 1200);
  });
});
"""
