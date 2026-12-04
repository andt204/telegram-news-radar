# 📡 Telegram News Radar

Bot Telegram tự động tổng hợp tin tức đa nguồn (**Telegram Channels, Reddit, RSS/Forum**), khử trùng lặp chéo giữa các nguồn, chấm điểm & lọc thông minh theo **nhu cầu quan tâm từng thời điểm (Dynamic Watchlist)** bằng **Google Gemini**, dịch sang tiếng Việt tự nhiên và phân phối tách riêng vào từng **Topic** trong Telegram Supergroup.

> 📘 **Xem bản hướng dẫn sử dụng chi tiết từng thao tác tại:** [HUONG_DAN_SU_DUNG.md](HUONG_DAN_SU_DUNG.md)

---

## ✨ Tính năng nổi bật

- **Thu thập đa nguồn trên 1 pipeline chung:**
  - **Telegram Channels** (cả kênh công khai lẫn kênh kín qua `Telethon` Userbot, hỗ trợ gom album nhiều ảnh).
  - **Reddit** (`r/vps`, `r/LocalLLaMA`, `r/ClaudeAI`... hỗ trợ tìm kiếm & lọc sẵn từ khóa từ gốc).
  - **RSS / Blog / Forum** (`LowEndBox`, `LowEndTalk`, `HackerNews`... tự dò link RSS từ trang chủ HTML và tự bóc nội dung đầy đủ bằng `trafilatura`).
- **Lọc theo mục tiêu động (`/watch` + `/mode strict|broad`):**
  - Tạo sẵn 2 mục mẫu phù hợp nhu cầu săn **Gói đăng ký & Credit AI** (`ai_plans`) và **Free VPS & Cloud rẻ** (`free_vps`).
  - Mỗi mục Watchlist được gắn vào **Topic riêng** trong Group Telegram.
  - Bấm nút `👍 Chuẩn` / `👎 Sai nhu cầu` dưới mỗi tin để bot tự học và tránh lọc nhầm về sau.
- **Chống spam & trùng lặp 3 tầng:** Lọc từ khóa rác → Chuẩn hóa URL (loại bỏ `utm_*`, `ref`) → So khớp tiêu đề gần giống (`RapidFuzz`) trong 48h + **Chống bão tin lần đầu (Cold Start)** khi mới thêm nguồn RSS/Reddit.

---

## 🚀 Hướng dẫn cài đặt & chạy từng bước

### Bước 1: Chuẩn bị thông tin cần thiết

1. **Tạo Bot Telegram:** Nhắn `/newbot` cho `@BotFather` để lấy `BOT_TOKEN`.
2. **Tạo Group nhận tin (bật Topics):**
   - Tạo 1 Group Telegram mới → vào *Edit Group* → bật **Topics** (nhóm trở thành Forum Supergroup).
   - Tạo sẵn các Topic bạn muốn tách riêng, ví dụ: `#Gói-AI`, `#Free-VPS`, `#Tổng-hợp-Digest`.
   - Thêm con Bot vừa tạo vào Group đó và cấp quyền **Admin (Quản trị viên)** để Bot gửi tin vào các Topic.
3. **Lấy Gemini API Key:** Tạo miễn phí tại [Google AI Studio](https://aistudio.google.com/apikey).
4. *(Tùy chọn - nếu muốn đọc thêm các kênh Telegram khác)* Lấy `API_ID` và `API_HASH` tại [my.telegram.org](https://my.telegram.org) cho **tài khoản Telegram phụ**. *(Nếu bỏ qua bước này, Bot vẫn chạy hoàn toàn bình thường với Reddit & RSS).*

---

### Bước 2: Cấu hình `.env`

Copy file `.env.example` thành `.env` tại `D:\telegram-news-radar\.env` và điền `BOT_TOKEN`, `GEMINI_API_KEY`:

```powershell
cd D:\telegram-news-radar
Copy-Item .env.example .env
```

Để lấy `ADMIN_USER_IDS` và `TARGET_GROUP_ID` nhanh nhất:
1. Tạm điền `BOT_TOKEN` và `GEMINI_API_KEY` vào `.env`, chạy bot lên.
2. Nhắn `/id` riêng cho Bot để lấy **User ID** của bạn → điền vào `ADMIN_USER_IDS`.
3. Vào Group nhận tin gõ `/id` để lấy **Chat ID** (số âm dạng `-100xxxxxxxxxx`) → điền vào `TARGET_GROUP_ID`.
4. Khởi động lại bot.

---

### Bước 3: (Tùy chọn) Đăng nhập Userbot để đọc các kênh Telegram khác

Chỉ cần chạy **1 lần duy nhất** (dùng **nick Telegram phụ**, không dùng nick chính):

```powershell
D:\telegram-news-radar\.venv\Scripts\python.exe D:\telegram-news-radar\scripts\auth_telethon.py
```

Nhập số điện thoại và mã OTP đăng nhập. File phiên đăng nhập sẽ được lưu tại `data/telethon.session`.

---

### Bước 4: Khởi chạy Bot

#### Cách A: Chạy trực tiếp trên Windows
```powershell
D:\telegram-news-radar\.venv\Scripts\python.exe -m app.main
```

#### Cách B: Chạy nền 24/7 bằng Docker Compose (Khuyên dùng)
```powershell
cd D:\telegram-news-radar
docker compose up -d --build
```
Xem log chạy thực tế:
```powershell
docker compose logs -f news-radar
```

---

## 🎮 Các lệnh điều khiển ngay trên Telegram

### 1. Gán từng Topic riêng cho từng nhu cầu (Quan trọng)
Vào thẳng Topic tương ứng trong Group của bạn và gõ lệnh:
- Trong Topic `#Gói-AI`: `/topic bind ai_plans`
- Trong Topic `#Free-VPS`: `/topic bind free_vps`
- Trong Topic `#Tổng-hợp-Digest`: `/topic bind Digest`

### 2. Quản lý phạm vi quan tâm (`/watch`, `/mode`, `/threshold`)
- `/watch list` — Xem danh sách mục quan tâm kèm nút bấm bật (`✅ Bật`), gom cuối ngày (`🌙 Digest`), hoặc tạm tắt (`⏸ Tắt`).
- `/watch add Tên mục | Mô tả chi tiết cần săn | Điều kiện loại trừ` — Thêm mối quan tâm mới.
- `/mode strict` — Chỉ nhận tin khớp các mục Watchlist đang bật.
- `/mode broad` — Nhận cả tin khớp Watchlist lẫn tin công nghệ/AI/deal quan trọng.
- `/threshold 8` — Nâng độ khắt khe lên 8/10.

### 3. Thêm & quản lý nguồn đọc (`/source`)
- **Forward 1 chạm:** Chuyển tiếp (Forward) 1 bài bất kỳ từ kênh Telegram vào chat riêng với Bot → bấm `✅ Theo dõi kênh này`.
- **Đồng bộ kênh đã join (hỗ trợ kênh kín):** `/source sync_tg`.
- **Thêm bằng lệnh:**
  - Telegram: `/source add @ten_kenh`
  - Reddit: `/source add r/vps+selfhosted | free OR promo OR credit`
  - Web/RSS: `/source add https://lowendbox.com` *(Bot tự dò link RSS)*
- **Nạp nhiều nguồn cùng lúc:** `/source import` rồi xuống dòng dán danh sách.
- `/source list` — Xem danh sách kèm nút bật/tắt, quét thử (`🔄`), hoặc xóa (`🗑`).

---

## 🧪 Chạy kiểm thử tự động

```powershell
D:\telegram-news-radar\.venv\Scripts\pytest.exe D:\telegram-news-radar\tests -v
```
