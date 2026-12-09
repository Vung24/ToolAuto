# ToolsAuto — Tự động cắt video YouTube (10 phút 16:9) & lên lịch mỗi ngày 1 bài lên Fanpage Facebook

Sau khi clone, chạy Copy-Item config/settings.example.json config/settings.json trong PowerShell, rồi điền URL Google Sheet và thông tin Fanpage của bạn.

## Cấu trúc thư mục gọn gàng (`d:\ToolsAuto`)
- `config\settings.json` — Cấu hình Fanpage (`MIN 김지유`, `asset_id=1379507415255447`), giờ đăng mặc định (`21:00` mỗi ngày), thời lượng cắt (`600s` = 10 phút), **tự tạo & chèn Thumbnail nổi bật đầu video** (`thumbnail`), CapCut.
- `data\models\` — Mô hình nhận diện khuôn mặt YuNet (`face_detection_yunet_2023mar.onnx`) để chấm điểm & cắt khung hình thumbnail thông minh theo nhân vật.
- `input\links.txt` — Nơi dán danh sách 10 link YouTube mỗi ngày (mỗi dòng 1 link, hoặc `URL | Tiêu đề tùy chỉnh`).
- `output\ready\` — Video MP4 16:9 đã cắt xong, đang chờ slot lên lịch.
- `output\scheduled\` — Video MP4 đã lên lịch thành công lên Facebook.
- `output\dubbed\` — Video MP4 + phụ đề `.vi.srt` + giọng đọc `.vi.mp3` chuyển trực tiếp từ link Sub Mỹ → Sub Việt + Voice.
- `data\fb_profile\` — Phiên đăng nhập Facebook đã lưu cục bộ (không xóa thư mục này).
- `data\queue.json` — Lịch sử hàng đợi & lịch đăng từng ngày (video đã dựng + hẹn FB xong tự chuyển trạng thái `done` / **✓ Đã xong** để chống trùng và giữ nguyên slot ngày).
- `scripts\google_sheet_apps_script.gs` — Mã Google Apps Script Web App cài 1 lần (30 giây) vào Google Sheet để tự tạo cột **`đã xong`** (Checkbox `☑`) + **`lịch đăng FB`** và tự động đánh tích mỗi khi video hẹn lịch xong.
- `data\logs\` — Ảnh chụp màn hình kiểm chứng trước/sau khi lên lịch Facebook.
- `scripts\` — 6 file bấm đúp nhanh:
  0. `0_open_web_studio.bat` — **Mở giao diện Web ToolsAuto Studio** (`http://127.0.0.1:8787`) kết nối sẵn Google Sheet (`66+` video), dán link thủ công, chọn cắt 1 video 10 phút hoặc chuỗi 5 tập 3–5 phút, **tự động chuyển link Sub Mỹ → Sub Việt + Voice AI** (hoặc dùng tab riêng `🎙️ Sub Mỹ → Việt`), đẩy CapCut và theo dõi lịch đăng Facebook trực quan.
  1. `1_login_facebook.bat` — Đăng nhập lại Facebook nếu phiên hết hạn.
  2. `2_run_daily_batch.bat` — Chạy tự động toàn bộ hàng đợi (`input\links.txt` + `data\queue.json`).
  3. `3_check_status.bat` — Xem nhanh trạng thái hàng đợi và ngày đăng tiếp theo.
  4. `4_sync_sheet_10_videos.bat` — Lấy thẳng **10 video mới tiếp theo** từ Google Sheet và tự dựng + lên lịch đăng từng ngày luôn.
  5. `5_sub_my_sang_viet_voice.bat` — **Tool chuyển nhanh Link Sub Mỹ (EN) → Sub Việt + Voice AI** (dán trực tiếp link hoặc bấm Enter mở ngay tab Web Studio).
- `src\toolsauto\` — Mã nguồn chính.
- `tests\` — Unit test (`pytest -v`).
- `work\` — Thư mục tạm khi tải/cắt video (tự động dọn sau khi dựng xong để tiết kiệm ổ cứng).

## Chạy nhanh bằng dòng lệnh
```powershell
$env:PYTHONPATH="d:\ToolsAuto\src"
python -m toolsauto.cli status
python -m toolsauto.cli add "https://www.youtube.com/watch?v=VIDEO_ID"
python -m toolsauto.cli run
python -m toolsauto.cli make-thumb --video "output\ready\video.mp4" --ratio 16:9 --style vivid --prepend-out "output\ready\video_with_thumb.mp4"
python -m toolsauto.cli dub "https://www.youtube.com/watch?v=VIDEO_ID" --mode auto_en --voice vi-VN-HoaiMyNeural
python -m toolsauto.cli dub "https://www.youtube.com/watch?v=VIDEO_ID" --check-only
```
