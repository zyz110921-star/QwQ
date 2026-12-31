/* Build a real .docx (OOXML) from rendered lesson-plan HTML, fully offline.
 *
 * The previous "下载 Word" created a .doc file containing HTML, which Windows
 * Word tolerates but macOS apps (Pages, TextEdit, WPS, Quick Look) often
 * cannot open.  This module walks the rendered document DOM and writes a
 * minimal valid WordprocessingML package with a tiny store-only ZIP writer,
 * so the downloaded file opens on Windows, macOS and Linux alike.
 */
(function (root) {
  "use strict";

  var W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main";
  var REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships";

  var CONTENT_TYPES =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>' +
    '<Default Extension="xml" ContentType="application/xml"/>' +
    '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>' +
    "</Types>";

  var ROOT_RELS =
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
    '<Relationships xmlns="' + REL_NS + '">' +
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>' +
    "</Relationships>";

  var FONT_EAST_ASIA = "宋体";
  var FONT_LATIN = "Calibri";
  var FONT_MONO = "Consolas";

  var CRC_TABLE = (function () {
    var table = new Uint32Array(256);
    for (var n = 0; n < 256; n += 1) {
      var c = n;
      for (var k = 0; k < 8; k += 1) {
        c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      }
      table[n] = c >>> 0;
    }
    return table;
  })();

  function crc32(bytes) {
    var crc = 0xffffffff;
    for (var i = 0; i < bytes.length; i += 1) {
      crc = (crc >>> 8) ^ CRC_TABLE[(crc ^ bytes[i]) & 0xff];
    }
    return (crc ^ 0xffffffff) >>> 0;
  }

  function encoder() {
    return new TextEncoder();
  }

  // Store-only ZIP (method 0).  Files are tiny; compression would add code for
  // no real benefit, and every unzip implementation supports stored entries.
  function makeZip(files) {
    var enc = encoder();
    var chunks = [];
    var central = [];
    var offset = 0;
    var now = new Date();
    var dosTime = ((now.getHours() & 31) << 11) | ((now.getMinutes() & 63) << 5) | ((now.getSeconds() / 2) & 31);
    var dosDate = (((now.getFullYear() - 1980) & 127) << 9) | (((now.getMonth() + 1) & 15) << 5) | (now.getDate() & 31);

    files.forEach(function (file) {
      var name = enc.encode(file.name);
      var data = enc.encode(file.data);
      var crc = crc32(data);

      var local = new Uint8Array(30 + name.length);
      var lv = new DataView(local.buffer);
      lv.setUint32(0, 0x04034b50, true);
      lv.setUint16(4, 20, true);
      lv.setUint16(6, 0x0800, true);
      lv.setUint16(8, 0, true);
      lv.setUint16(10, dosTime, true);
      lv.setUint16(12, dosDate, true);
      lv.setUint32(14, crc, true);
      lv.setUint32(18, data.length, true);
      lv.setUint32(22, data.length, true);
      lv.setUint16(26, name.length, true);
      lv.setUint16(28, 0, true);
      local.set(name, 30);
      chunks.push(local, data);

      var dir = new Uint8Array(46 + name.length);
      var dv = new DataView(dir.buffer);
      dv.setUint32(0, 0x02014b50, true);
      dv.setUint16(4, 20, true);
      dv.setUint16(6, 20, true);
      dv.setUint16(8, 0x0800, true);
      dv.setUint16(10, 0, true);
      dv.setUint16(12, dosTime, true);
      dv.setUint16(14, dosDate, true);
      dv.setUint32(16, crc, true);
      dv.setUint32(20, data.length, true);
      dv.setUint32(24, data.length, true);
      dv.setUint16(28, name.length, true);
      dv.setUint16(30, 0, true);
      dv.setUint16(32, 0, true);
      dv.setUint16(34, 0, true);
      dv.setUint16(36, 0, true);
      dv.setUint32(38, 0, true);
      dv.setUint32(42, offset, true);
      dir.set(name, 46);
      central.push(dir);
      offset += local.length + data.length;
    });

    var centralSize = central.reduce(function (total, part) { return total + part.length; }, 0);
    var end = new Uint8Array(22);
    var ev = new DataView(end.buffer);
    ev.setUint32(0, 0x06054b50, true);
    ev.setUint16(4, 0, true);
    ev.setUint16(6, 0, true);
    ev.setUint16(8, files.length, true);
    ev.setUint16(10, files.length, true);
    ev.setUint32(12, centralSize, true);
    ev.setUint32(16, offset, true);
    ev.setUint16(20, 0, true);

    var total = offset + centralSize + end.length;
    var out = new Uint8Array(total);
    var pos = 0;
    chunks.concat(central, [end]).forEach(function (part) {
      out.set(part, pos);
      pos += part.length;
    });
    return out;
  }

  function escapeXml(text) {
    return String(text === undefined || text === null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&apos;")
      // OOXML cannot contain most C0 control characters.
      .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, "");
  }

  function textRuns(text) {
    return String(text === undefined || text === null ? "" : text)
      .replace(/\r\n?/g, "\n")
      .split("\n")
      .map(function (part, index) {
        return (index ? "<w:br/>" : "") + '<w:t xml:space="preserve">' + escapeXml(part) + "</w:t>";
      })
      .join("");
  }

  function runXml(run, options) {
    if (run.break) return "<w:r><w:br/></w:r>";
    var text = run.text;
    if (!text) return "";
    var opts = options || {};
    var size = run.code ? 22 : (opts.size || 24);
    var props = [];
    props.push(
      '<w:rFonts w:ascii="' + (run.code ? FONT_MONO : FONT_LATIN) +
      '" w:hAnsi="' + (run.code ? FONT_MONO : FONT_LATIN) +
      '" w:eastAsia="' + FONT_EAST_ASIA + '"/>'
    );
    if (run.bold || opts.bold) props.push("<w:b/><w:bCs/>");
    if (run.italic) props.push("<w:i/><w:iCs/>");
    props.push('<w:sz w:val="' + size + '"/><w:szCs w:val="' + size + '"/>');
    return "<w:r><w:rPr>" + props.join("") + "</w:rPr>" + textRuns(text) + "</w:r>";
  }

  function paragraphXml(runs, options) {
    var opts = options || {};
    var after = opts.spacingAfter === undefined ? 120 : opts.spacingAfter;
    var before = opts.spacingBefore || 0;
    var line = opts.line || 360;
    var pPr =
      "<w:pPr>" +
      '<w:spacing w:before="' + before + '" w:after="' + after +
      '" w:line="' + line + '" w:lineRule="auto"/>' +
      (opts.indent ? '<w:ind w:left="360" w:hanging="240"/>' : "") +
      "</w:pPr>";
    var body = (runs || []).map(function (run) { return runXml(run, opts); }).join("");
    return "<w:p>" + pPr + body + "</w:p>";
  }

  var HEADING_SIZES = { 1: 40, 2: 36, 3: 32, 4: 30, 5: 28, 6: 26 };

  function tableXml(rows) {
    var columnCount = 1;
    (rows || []).forEach(function (cells) {
      if (cells && cells.length > columnCount) columnCount = cells.length;
    });
    var totalWidth = 9360;
    var columnWidth = Math.floor(totalWidth / columnCount);
    var border = function (tag) {
      return "<w:" + tag + ' w:val="single" w:sz="4" w:space="0" w:color="999999"/>';
    };
    var grid = "";
    for (var c = 0; c < columnCount; c += 1) {
      grid += '<w:gridCol w:w="' + columnWidth + '"/>';
    }
    var rowXml = (rows || []).map(function (cells) {
      var cellXml = "";
      for (var i = 0; i < columnCount; i += 1) {
        var runs = (cells && cells[i]) || [];
        cellXml +=
          "<w:tc><w:tcPr><w:tcW w:w=\"" + columnWidth + '" w:type="dxa"/></w:tcPr>' +
          paragraphXml(runs, { spacingAfter: 40, line: 300 }) +
          "</w:tc>";
      }
      return "<w:tr>" + cellXml + "</w:tr>";
    }).join("");
    return (
      "<w:tbl><w:tblPr><w:tblW w:w=\"0\" w:type=\"auto\"/><w:tblBorders>" +
      border("top") + border("left") + border("bottom") + border("right") +
      border("insideH") + border("insideV") +
      "</w:tblBorders></w:tblPr>" +
      "<w:tblGrid>" + grid + "</w:tblGrid>" + rowXml + "</w:tbl>"
    );
  }

  function blocksToXml(blocks) {
    var parts = [];
    (blocks || []).forEach(function (block) {
      if (block.type === "heading") {
        parts.push(paragraphXml(block.runs, {
          size: HEADING_SIZES[block.level] || 30,
          bold: true,
          spacingBefore: 180,
          spacingAfter: 100,
          line: 300,
        }));
      } else if (block.type === "list") {
        (block.items || []).forEach(function (runs, index) {
          var prefix = block.ordered ? (index + 1) + ". " : "• ";
          parts.push(paragraphXml(
            [{ text: prefix }].concat(runs || []),
            { spacingAfter: 60, line: 330, indent: true }
          ));
        });
      } else if (block.type === "table") {
        parts.push(tableXml(block.rows));
        parts.push(paragraphXml([], { spacingAfter: 80 }));
      } else {
        parts.push(paragraphXml(block.runs, {
          spacingAfter: 120,
          line: 360,
        }));
      }
    });
    if (!parts.length) parts.push(paragraphXml([]));
    return parts.join("");
  }

  function extractRuns(node, base) {
    var runs = [];
    var baseStyle = base || {};
    function walk(current, inherited) {
      if (!current) return;
      if (current.nodeType === 3) {
        var value = String(current.textContent || "");
        if (value) {
          runs.push({
            text: value,
            bold: !!inherited.bold,
            italic: !!inherited.italic,
            code: !!inherited.code,
          });
        }
        return;
      }
      if (current.nodeType !== 1) return;
      var tag = String(current.tagName || "").toUpperCase();
      if (tag === "BR") {
        runs.push({ break: true });
        return;
      }
      var style = {
        bold: !!inherited.bold,
        italic: !!inherited.italic,
        code: !!inherited.code,
      };
      if (tag === "STRONG" || tag === "B") style.bold = true;
      if (tag === "EM" || tag === "I") style.italic = true;
      if (tag === "CODE") style.code = true;
      var children = current.childNodes || [];
      for (var i = 0; i < children.length; i += 1) walk(children[i], style);
    }
    walk(node, baseStyle);
    return runs;
  }

  function blocksFromContainer(container) {
    var blocks = [];
    var children = (container && container.childNodes) || [];
    for (var i = 0; i < children.length; i += 1) {
      var node = children[i];
      if (!node) continue;
      if (node.nodeType === 3) {
        if (String(node.textContent || "").trim()) {
          blocks.push({ type: "paragraph", runs: [{ text: String(node.textContent) }] });
        }
        continue;
      }
      if (node.nodeType !== 1) continue;
      var tag = String(node.tagName || "").toUpperCase();
      if (/^H[1-6]$/.test(tag)) {
        blocks.push({
          type: "heading",
          level: Number(tag.slice(1)),
          runs: extractRuns(node, { bold: true }),
        });
      } else if (tag === "UL" || tag === "OL") {
        var items = [];
        var listChildren = node.childNodes || [];
        for (var j = 0; j < listChildren.length; j += 1) {
          var item = listChildren[j];
          if (item && item.nodeType === 1 && String(item.tagName || "").toUpperCase() === "LI") {
            items.push(extractRuns(item, {}));
          }
        }
        blocks.push({ type: "list", ordered: tag === "OL", items: items });
      } else if (tag === "TABLE") {
        var rows = [];
        function collectRows(parent) {
          var rowNodes = parent.childNodes || [];
          for (var r = 0; r < rowNodes.length; r += 1) {
            var rowNode = rowNodes[r];
            if (!rowNode || rowNode.nodeType !== 1) continue;
            var rowTag = String(rowNode.tagName || "").toUpperCase();
            if (rowTag === "THEAD" || rowTag === "TBODY" || rowTag === "TFOOT") {
              collectRows(rowNode);
              continue;
            }
            if (rowTag !== "TR") continue;
            var cells = [];
            var cellNodes = rowNode.childNodes || [];
            for (var k = 0; k < cellNodes.length; k += 1) {
              var cell = cellNodes[k];
              if (!cell || cell.nodeType !== 1) continue;
              var cellTag = String(cell.tagName || "").toUpperCase();
              if (cellTag !== "TD" && cellTag !== "TH") continue;
              cells.push(extractRuns(cell, { bold: cellTag === "TH" }));
            }
            rows.push(cells);
          }
        }
        collectRows(node);
        blocks.push({ type: "table", rows: rows });
      } else if (tag === "PRE") {
        blocks.push({
          type: "paragraph",
          runs: [{ text: node.textContent || "", code: true }],
        });
      } else {
        blocks.push({ type: "paragraph", runs: extractRuns(node, {}) });
      }
    }
    return blocks;
  }

  function documentXml(blocks) {
    return (
      '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' +
      '<w:document xmlns:w="' + W_NS + '"><w:body>' +
      blocksToXml(blocks) +
      "<w:sectPr>" +
      '<w:pgSz w:w="11906" w:h="16838"/>' +
      '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/>' +
      "</w:sectPr>" +
      "</w:body></w:document>"
    );
  }

  function buildDocxFromBlocks(blocks) {
    return makeZip([
      { name: "[Content_Types].xml", data: CONTENT_TYPES },
      { name: "_rels/.rels", data: ROOT_RELS },
      { name: "word/document.xml", data: documentXml(blocks) },
    ]);
  }

  function buildDocx(container) {
    return buildDocxFromBlocks(blocksFromContainer(container));
  }

  var api = {
    buildDocx: buildDocx,
    buildDocxFromBlocks: buildDocxFromBlocks,
    blocksFromContainer: blocksFromContainer,
  };

  if (root) root.QwQDocx = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof window !== "undefined" ? window : globalThis);
