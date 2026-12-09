/**
 * ToolsAuto — Google Apps Script Webhook (tự tạo cột 'đã xong' dạng ô tích Checkbox + 'lịch đăng FB')
 *
 * CÁCH CÀI ĐẶT 1 LẦN (30 GIÂY):
 * 1. Mở Google Sheet của bạn -> trên menu chọn: Tiện ích mở rộng -> Apps Script
 * 2. Xóa code mẫu cũ, dán toàn bộ đoạn code này vào -> bấm Lưu (Ctrl+S)
 * 3. Bấm nút "Triển khai" (Deploy) góc trên phải -> "Tùy chọn triển khai mới" (New deployment)
 * 4. Loại: "Ứng dụng web" (Web app)
 *    - Thực thi dưới dạng: Tôi (Me)
 *    - Người có quyền truy cập: Bất kỳ ai (Anyone)
 * 5. Bấm "Triển khai" -> cấp quyền -> Copy đường link dạng:
 *    https://script.google.com/macros/s/...../exec
 * 6. Dán link đó vào mục "Webhook ghi dấu tích Sheet" trong ToolsAuto Studio -> bấm "Lưu & Test"!
 */

function extractYouTubeId_(text) {
  if (!text) return "";
  var s = String(text).trim();
  var m = s.match(/(?:v=|youtu\.be\/|shorts\/|embed\/)([A-Za-z0-9_-]{11})/);
  if (m) return m[1];
  if (/^[A-Za-z0-9_-]{11}$/.test(s)) return s;
  return "";
}

function ensureStatusColumns_(sheet) {
  var lastCol = Math.max(sheet.getLastColumn(), 3);
  var headers = sheet.getRange(1, 1, 1, lastCol).getValues()[0];
  var doneCol = -1;
  var schedCol = -1;
  var linkCol = -1;

  for (var i = 0; i < headers.length; i++) {
    var h = String(headers[i] || "").trim().toLowerCase();
    if (linkCol === -1 && (h.indexOf("link") >= 0 || h.indexOf("url") >= 0 || h.indexOf("video") >= 0)) {
      linkCol = i + 1;
    }
    if (doneCol === -1 && (h.indexOf("đã xong") >= 0 || h.indexOf("da xong") >= 0 || h === "done" || h === "xong" || h.indexOf("trạng thái") >= 0)) {
      doneCol = i + 1;
    }
    if (schedCol === -1 && (h.indexOf("lịch") >= 0 || h.indexOf("schedule") >= 0)) {
      schedCol = i + 1;
    }
  }

  if (linkCol === -1) linkCol = 2;

  if (doneCol === -1) {
    doneCol = sheet.getLastColumn() + 1;
    sheet.getRange(1, doneCol).setValue("đã xong").setFontWeight("bold");
  }
  if (schedCol === -1) {
    schedCol = sheet.getLastColumn() + 1;
    sheet.getRange(1, schedCol).setValue("lịch đăng FB").setFontWeight("bold");
  }

  // Chèn ô tích Checkbox thật cho toàn bộ các dòng có dữ liệu
  var lastRow = sheet.getLastRow();
  if (lastRow >= 2) {
    var cbRange = sheet.getRange(2, doneCol, lastRow - 1, 1);
    cbRange.insertCheckboxes();
  }

  return { linkCol: linkCol, doneCol: doneCol, schedCol: schedCol };
}

function doPost(e) {
  try {
    var payload = JSON.parse(e.postData.contents || "{}");
    var ss = SpreadsheetApp.getActiveSpreadsheet();
    var sheet = ss.getSheets()[0];
    var cols = ensureStatusColumns_(sheet);

    if (payload.action === "ensure_columns") {
      return ContentService.createTextOutput(JSON.stringify({
        ok: true,
        sheet_name: sheet.getName(),
        done_col: cols.doneCol,
        sched_col: cols.schedCol
      })).setMimeType(ContentService.MimeType.JSON);
    }

    var targetId = extractYouTubeId_(payload.video_id || payload.url || "");
    if (!targetId) {
      return ContentService.createTextOutput(JSON.stringify({ ok: false, reason: "missing_video_id" }))
        .setMimeType(ContentService.MimeType.JSON);
    }

    var lastRow = sheet.getLastRow();
    var matchedRow = -1;
    if (lastRow >= 2) {
      var values = sheet.getRange(2, 1, lastRow - 1, sheet.getLastColumn()).getValues();
      for (var r = 0; r < values.length; r++) {
        var rowArr = values[r];
        var cand = extractYouTubeId_(rowArr[cols.linkCol - 1]);
        if (!cand) {
          for (var c = 0; c < rowArr.length; c++) {
            cand = extractYouTubeId_(rowArr[c]);
            if (cand) break;
          }
        }
        if (cand === targetId) {
          matchedRow = r + 2;
          break;
        }
      }
    }

    // Nếu video không có sẵn trong Sheet (ví dụ dán tay), tự thêm dòng mới ở cuối
    if (matchedRow === -1) {
      matchedRow = lastRow + 1;
      sheet.getRange(matchedRow, 1).setValue(payload.title || targetId);
      sheet.getRange(matchedRow, cols.linkCol).setValue(payload.url || ("https://www.youtube.com/watch?v=" + targetId));
    }

    var cbCell = sheet.getRange(matchedRow, cols.doneCol);
    cbCell.insertCheckboxes();
    cbCell.setValue(true);
    if (payload.scheduled_at) {
      sheet.getRange(matchedRow, cols.schedCol).setValue(payload.scheduled_at);
    }

    return ContentService.createTextOutput(JSON.stringify({
      ok: true,
      row: matchedRow,
      video_id: targetId,
      marked: true
    })).setMimeType(ContentService.MimeType.JSON);
  } catch (err) {
    return ContentService.createTextOutput(JSON.stringify({ ok: false, reason: String(err) }))
      .setMimeType(ContentService.MimeType.JSON);
  }
}
