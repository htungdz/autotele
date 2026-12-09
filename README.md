# TKGame & ET88 Auto-Bet + Auto Code OCR Bot

Hệ thống Telegram gộp **2 game duy nhất (TKGame & ET88)** (đã loại bỏ hoàn toàn LC79) và tích hợp sẵn **Auto Code OCR đa tài khoản**.

## Tính năng chính
1. **2 Game: TKGame & ET88**: Quản lý cược tự động, gấp thếp, bù lỗ, tự rút, báo cáo sổ cái riêng từng phòng.
2. **🎁 Auto Code OCR (Kênh `-1004461619286` → Bot `@tkgame` `8415539106`)**:
   - Đọc ảnh phát code bằng `RapidOCR`, tự động nhận diện và **bỏ qua các mã đã bị gạch đỏ** (OpenCV HSV).
   - Quét realtime cả tin nhắn mới lẫn tin nhắn chỉnh sửa ảnh (`NewMessage` + `MessageEdited` + `Active Polling`).
   - **Đa tài khoản Telegram**: Tự động chia code song song cho toàn bộ tài khoản trong `sessions/`, giới hạn tối đa **2 code thành công / tài khoản / đợt**, báo ngay kết quả `"Đổi thưởng thành công"` về bot điều khiển.

## Cài đặt & Chạy
```bash
pip install -r requirements.txt
```
Thiết lập biến môi trường (`TG_API_ID`, `TG_API_HASH`, `TG_BOT_TOKEN`, `TG_OWNER_ID`):
- **Chạy qua Bot điều khiển Telegram (khuyên dùng)**:
  ```bash
  python token_bot.py
  ```
  Trong bot bấm **Kết nối thêm tài khoản** (`/add`) để quét QR thêm bao nhiêu tài khoản Telegram tùy ý, sau đó chọn **🎁 Auto Code OCR (TKGame)** → **Bật Auto Code (Tất cả TK)**, hoặc vào **Các phòng của tôi** để bật cược **TKGame / ET88**.
- **Thêm nhiều tài khoản bằng SĐT + OTP qua Terminal**:
  ```bash
  python add_account_cli.py
  ```
- **Chạy riêng Auto Code OCR không cần Bot Token**:
  ```bash
  python run_autocode_cli.py
  ```
