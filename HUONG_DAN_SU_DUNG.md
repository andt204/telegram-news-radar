# 📘 Hướng dẫn sử dụng Telegram News Radar (`@andz_news_radar_bot`)

Tài liệu này hướng dẫn chi tiết cách vận hành, lọc tin theo nhu cầu hiện tại, thêm nguồn đa kênh và xử lý các lỗi thường gặp cho hệ thống tại `D:\telegram-news-radar`.

---

## Phần 1: Thiết lập lần đầu trên Group Telegram (2 phút)

Khi Group bật chế độ **Topics**, màn hình ngoài chỉ hiện danh sách chủ đề và **không có ô nhập tin nhắn**. Để gán luồng nhận tin cho từng nhu cầu, bạn làm như sau:

1. **Tạo sẵn các Topic trong Group của bạn** (bấm vào dấu `⋮` hoặc biểu tượng tạo Topic):
   * Các Topic cho nhu cầu hiện tại (Watchlist): `#Gói-AI`, `#Free-VPS`
   * Topic gom bản tin cuối ngày: `#Tổng-hợp`
   * *(Tùy chọn - dùng khi bật `/mode broad`)*: `#AI`, `#Công-nghệ`, `#Săn-Sale`, `#Crypto`, `#MMO`
2. **Đảm bảo bot `@andz_news_radar_bot` đã được cấp quyền Admin** trong Group (bật tối thiểu quyền gửi tin nhắn & quản lý Topics).
3. **Bấm mở vào bên trong từng Topic** để hiện ô chat, rồi gõ `/topic` để bấm nút gán 1 chạm (hoặc gõ trực tiếp lệnh `/topic bind`):

| Bạn đang đứng trong Topic nào | Gõ đúng lệnh này | Ý nghĩa |
| :--- | :--- | :--- |
| `#Gói-AI` | `/topic bind ai_plans` | Tin săn gói đăng ký AI, credit miễn phí sẽ bắn riêng vào đây |
| `#Free-VPS` | `/topic bind free_vps` | Tin Free VPS, Cloud Free Tier, VPS < \$3/tháng bắn riêng vào đây |
| `#Tổng-hợp` | `/topic bind Digest` | Bản tin tổng hợp cuối ngày (mặc định 21:00) bắn vào đây |
| `#AI` *(tùy chọn)* | `/topic bind AI` | Dùng khi chuyển sang `/mode broad` hoặc làm fallback |
| `#Công-nghệ` *(tùy chọn)* | `/topic bind Tech` | Dùng khi chuyển sang `/mode broad` |
| `#Săn-Sale` *(tùy chọn)* | `/topic bind Deal` | Dùng khi chuyển sang `/mode broad` |
| `#Crypto` *(tùy chọn)* | `/topic bind Crypto` | Dùng khi chuyển sang `/mode broad` |
| `#MMO` *(tùy chọn)* | `/topic bind MMO` | Dùng khi chuyển sang `/mode broad` |

*(Ghi chú: Bạn có thể kiểm tra lại toàn bộ Topic đã gán bằng lệnh `/topic list`)*.

---

## Phần 2: Bảng tra cứu toàn bộ lệnh điều khiển Bot

Bạn có thể nhắn các lệnh sau **vào chat riêng với `@andz_news_radar_bot`** hoặc **trong bất kỳ Topic nào của Group** (riêng `/topic bind` bắt buộc phải gõ đúng bên trong Topic muốn gán). Chỉ tài khoản nằm trong `ADMIN_USER_IDS` mới dùng được các lệnh quản trị.

| Lệnh | Cú pháp & Ví dụ | Công dụng |
| :--- | :--- | :--- |
| `/menu` | `/menu` (hoặc `/start` ở chat riêng) | Mở **Bảng điều khiển nút bấm trực quan** & thanh nút cố định dưới đáy |
| `/id` | `/id` | Xem `User ID`, `Chat ID` và `Topic Thread ID` hiện tại |
| `/help` | `/help` | Xem nhanh danh sách lệnh trên Telegram |
| `/status` | `/status` | Xem chế độ lọc, ngưỡng điểm, AI model, trạng thái Userbot, Watchlist & thống kê 24h |
| `/mode` | `/mode strict` hoặc `/mode broad` | Đổi chế độ thu hẹp (`strict`) hoặc mở rộng (`broad`) |
| `/threshold` | `/threshold 8` | Chỉnh ngưỡng điểm khớp nhu cầu từ `1` đến `10` (mặc định `7`) |
| `/watch list` | `/watch list` | Xem danh sách mục quan tâm kèm nút bấm đổi trạng thái / xóa |
| `/watch add` | `/watch add Gói Cloud AI \| Khuyến mãi GPU, credit AI miễn phí \| Bỏ qua tin tuyển dụng` | Thêm nhu cầu săn tin mới (ngăn cách bằng dấu `\|`) |
| `/watch del` | `/watch del 3` hoặc `/watch del goi_cloud_ai` | Xóa vĩnh viễn 1 mục Watchlist theo ID hoặc slug |
| `/topic list` | `/topic list` | Xem mục nào đang gắn vào `thread_id` nào |
| `/topic bind` | `/topic bind ai_plans` | Gắn Topic hiện tại làm nơi nhận tin cho Watchlist hoặc chủ đề |
| `/source list` | `/source list` | Danh sách nguồn kèm nút **Bật/Tắt**, **Quét thử (`🔄`)**, **Xóa (`🗑`)** |
| `/source add` | `/source add @kenh` / `r/vps` / `https://...` | Thêm 1 nguồn mới (Telegram / Reddit / RSS / Website) |
| `/source import` | `/source import` *(xuống dòng dán nhiều nguồn)* | Nhập hàng loạt nhiều nguồn trong 1 tin nhắn |
| `/source sync_tg` | `/source sync_tg` | Liệt kê các kênh Userbot đã tham gia sẵn để tick theo dõi |
| `/block` | `/block list` \| `/block add casino` \| `/block del casino` | Quản lý từ khóa chặn rác (lọc trước khi gọi AI) |
| `/digest` | `/digest` | Ép gửi ngay bản tin tổng hợp từ hàng đợi Digest |

---

## Phần 3: Cách dùng tính năng "Thu hẹp phạm vi theo nhu cầu hiện tại"

Đây là tính năng cốt lõi giúp bot chỉ gửi đúng thứ bạn cần ở thời điểm hiện tại.

### 1. Hai chế độ lọc (`/mode`)
* **`/mode strict` (Mặc định — Tập trung tối đa):**
  Chỉ những bài viết **khớp với ít nhất 1 mục Watchlist đang bật (`✅ Bật`)** và có điểm AI ≥ `threshold` (mặc định `7/10`) mới được gửi ngay vào **Topic riêng của mục đó**. Mọi tin khác bị lọc bỏ.
* **`/mode broad` (Đọc rộng):**
  Tin khớp Watchlist vẫn vào đúng Topic riêng của mục Watchlist; các tin ngoài Watchlist nhưng thuộc chủ đề lớn (`AI`, `Tech`, `Deal`, `Crypto`, `MMO`) có độ quan trọng ≥ 4/10 sẽ được gửi vào Topic chung tương ứng.

### 2. Viết mô tả Watchlist sao cho AI lọc chuẩn nhất
Bot không lọc cứng theo từ khóa mà đọc **ý định bằng ngôn ngữ tự nhiên**. Khi dùng `/watch add`, hãy tách rõ 3 phần:
```text
/watch add Tên ngắn gọn | Mô tả rõ bạn đang muốn săn gì | Những thứ muốn loại trừ (tùy chọn)
```
**Ví dụ thực tế:**
* `/watch add Tool Dev giá rẻ | Tài khoản sinh viên, gói miễn phí hoặc giảm giá GitHub Copilot, JetBrains, Cursor, Windsurf, Warp, tên miền .dev/.tech miễn phí | Bỏ qua bài hướng dẫn lập trình cơ bản hoặc tuyển dụng`
* `/watch add Kèo Airdrop mới | Kèo testnet, retroactive, airdrop của dự án Layer 1/Layer 2 hoặc AI DePIN uy tín có hướng dẫn chi tiết | Bỏ qua kèo memecoin rác hoặc link giới thiệu casino`

Sau khi tạo xong, Bot sẽ báo `slug` (ví dụ `tool_dev_gia_re`) → Bạn vào Topic tương ứng gõ `/topic bind tool_dev_gia_re`.

### 3. Bật / Tắt nhanh không cần xóa (`/watch list`)
Khi bấm vào tên mục trong `/watch list`, trạng thái sẽ xoay vòng qua 3 mức:
* **`✅ Bật` (`active`):** Gửi ngay lập tức vào Topic riêng khi có tin khớp.
* **`🌙 Digest` (`digest_only`):** Không báo chuông ngay, gom vào bản tin tổng hợp cuối ngày lúc 21:00.
* **`⏸ Tắt` (`paused`):** Tạm ngưng theo dõi mục này khi bạn hết nhu cầu, giữ nguyên cấu hình để sau bật lại trong 1 chạm.

### 4. Dạy AI tránh gửi tin loãng bằng 1 chạm (`👍 / 👎`)
Dưới mỗi bài Bot gửi ra đều có sẵn nút **`[🔗 Bài gốc]`**, **`[👍 Chuẩn]`**, **`[👎 Sai nhu cầu]`**:
* Khi thấy bài nào AI bắt nhầm hoặc không đúng gu, bạn bấm **`👎 Sai nhu cầu`**.
* Bot tự động lưu tiêu đề bài đó vào danh sách *ví dụ loại trừ (negative examples)* của mục Watchlist tương ứng và nhồi vào prompt cho các lần quét sau để tránh lặp lại.

---

## Phần 4: 4 cách thêm nguồn tin mới (Telegram, Reddit, RSS/Web)

Bot tự nhận diện định dạng nguồn bạn nhập vào:

### Cách 1: Forward 1 chạm (Dành cho kênh Telegram)
Thấy bất kỳ kênh Telegram công khai hoặc kênh kín nào có tin hay, bạn chỉ cần **Forward (Chuyển tiếp) 1 bài bất kỳ** của kênh đó vào **chat riêng với `@andz_news_radar_bot`** → Bot tự nhận diện ID/username kênh gốc và hiện nút **`✅ Theo dõi kênh này`**.

### Cách 2: Đồng bộ kênh đã tham gia (`/source sync_tg`)
Dùng khi tài khoản Userbot phụ của bạn đã tham gia sẵn nhiều kênh (đặc biệt là **kênh Private/Kín** không có `@username`). Gõ `/source sync_tg` → tick chọn kênh muốn bật/tắt theo dõi.

### Cách 3: Thêm bằng lệnh `/source add`
* **Kênh Telegram:**
  `/source add @ten_kenh` hoặc `/source add https://t.me/ten_kenh`
* **Reddit (hỗ trợ gộp nhiều subreddit + lọc trước từ khóa từ gốc):**
  * Đọc toàn bộ bài mới: `/source add r/vps` hoặc `/source add r/ClaudeAI+OpenAI`
  * Chỉ kéo bài có từ khóa liên quan *(khuyên dùng để đỡ tốn lượt AI)*:
    `/source add r/vps+selfhosted+freebies | free OR promo OR coupon OR credit`
* **Website / Blog / Forum RSS:**
  * Dán thẳng link RSS: `/source add https://lowendbox.com/feed/`
  * Hoặc dán link trang chủ web: `/source add https://lowendbox.com` → Bot tự quét HTML để dò link RSS/Atom ẩn bên trong.

### Cách 4: Nạp nhiều nguồn một lúc (`/source import`)
Gửi 1 tin nhắn nhiều dòng (có thể trộn lẫn Telegram, Reddit, RSS):
```text
/source import
@kenh_ai_abc
r/LocalLLaMA+ClaudeAI | free OR credit OR pricing
https://lowendbox.com/feed/
```

> **Cơ chế chống bão tin (Cold Start):** Mọi nguồn RSS/Reddit mới thêm vào sẽ tự động đánh dấu mốc toàn bộ bài cũ ở lần quét đầu tiên, **chỉ dịch và gửi những bài mới xuất hiện từ thời điểm thêm trở đi**. Nếu muốn ép bot test thử 2 bài mới nhất của nguồn đó ngay lập tức, vào `/source list` và bấm nút **`🔄`**.

---

## Phần 5: Kích hoạt đọc các kênh Telegram khác (Telethon Userbot)

Hiện tại bot đang chạy chế độ **RSS/Reddit**. Khi nào bạn muốn bot tự đọc tin từ **các kênh Telegram của người khác**, thực hiện thêm 3 bước sau (nên dùng **tài khoản Telegram phụ**, không dùng nick chính):

1. Truy cập [my.telegram.org](https://my.telegram.org) → đăng nhập bằng SĐT của nick phụ → vào **API development tools** để tạo app lấy **`api_id`** và **`api_hash`**.
2. Điền 2 giá trị đó vào file [`D:\telegram-news-radar\.env`](file:///D:/telegram-news-radar/.env):
   ```env
   TELEGRAM_API_ID=12345678
   TELEGRAM_API_HASH=abcdef1234567890abcdef1234567890
   ```
3. Tắt bot đang chạy (nếu có), chạy script đăng nhập **1 lần duy nhất** trên PowerShell:
   ```powershell
   D:\telegram-news-radar\.venv\Scripts\python.exe D:\telegram-news-radar\scripts\auth_telethon.py
   ```
   Nhập SĐT + mã OTP Telegram gửi về để tạo file phiên `data/telethon.session`, sau đó khởi động lại bot bình thường.

**Nguyên tắc an toàn tránh khóa nick phụ:** Không join ồ ạt hàng chục kênh trong 1 phút (nên tự join tay 5–10 kênh/ngày bằng app Telegram rồi dùng `/source sync_tg`).

---

## Phần 6: Cách Bật / Tắt / Chạy nền 24/7

> ⚠️ **Lưu ý cực quan trọng:** Tại một thời điểm chỉ được chạy **1 phiên bản bot duy nhất** (hoặc chạy trực tiếp bằng Python trên Windows, **hoặc** chạy bằng Docker). Nếu bật cả 2 cùng lúc với cùng `BOT_TOKEN`, Telegram sẽ báo lỗi xung đột `TelegramConflictError`.

### Cách A: Chạy trực tiếp trên Windows PowerShell
```powershell
cd D:\telegram-news-radar
D:\telegram-news-radar\.venv\Scripts\python.exe -m app.main
```
*(Nhấn `Ctrl + C` trong cửa sổ terminal để dừng bot).*

### Cách B: Chạy nền 24/7 bằng Docker Compose (Khuyên dùng)
Trước khi bật Docker, hãy chắc chắn không có tiến trình `python.exe -m app.main` nào đang chạy ngầm.
```powershell
cd D:\telegram-news-radar

# Khởi chạy ngầm (tự khởi động lại khi bật máy)
docker compose up -d --build

# Xem log hoạt động theo thời gian thực
docker compose logs -f news-radar

# Khởi động lại sau khi sửa .env
docker compose restart news-radar

# Tắt bot
docker compose down
```

*(Tùy chọn nâng cao: Nếu muốn tạo RSS cho trang X/Twitter hoặc web không có RSS, bật kèm container RSSHub bằng lệnh `docker compose --profile rsshub up -d`).*

---

## Phần 7: Xử lý lỗi thường gặp (Troubleshooting)

1. **Lỗi Reddit `ConnectError: [Errno 11001] getaddrinfo failed` trong log:**
   * **Nguyên nhân:** Một số nhà mạng tại Việt Nam chặn phân giải DNS mặc định của `reddit.com`.
   * **Cách xử lý:** Đổi DNS máy tính/router sang Cloudflare (`1.1.1.1` / `1.0.0.1`) hoặc Google (`8.8.8.8`), hoặc bật Cloudflare WARP / VPN. Khi DNS thông, bot sẽ tự kéo Reddit bình thường ở chu kỳ quét tiếp theo (hoặc bạn bấm `🔄` trong `/source list` để kiểm tra ngay).
2. **Lỗi nguồn Forum/Blog trả về `403 Forbidden` (như LowEndTalk):**
   * Website nguồn đang bật tường lửa Cloudflare chống bot đọc trực tiếp RSS. Bạn có thể tạm bấm tắt nguồn đó trong `/source list` hoặc đi qua RSSHub / nguồn Telegram chia sẻ deal tương ứng.
3. **Bot nhận lệnh `/status` nhưng không gửi được tin vào Topic trong Group:**
   * Kiểm tra `TARGET_GROUP_ID` trong `.env` có đúng số âm `-100...` không.
   * Kiểm tra bot `@andz_news_radar_bot` đã được cấp quyền **Admin** và có quyền **Post Messages / Manage Topics** trong Group chưa.
   * Thử vào lại Topic và gõ `/topic bind <slug>` một lần nữa để chắc chắn `thread_id` đã lưu khớp.
4. **Kiểm tra nhanh lỗi hệ thống ở đâu?**
   * Mở file [`D:\telegram-news-radar\logs\radar.log`](file:///D:/telegram-news-radar/logs/radar.log) để xem chi tiết từng bài được chấm mấy điểm, bài nào bị chặn do trùng lặp hay lỗi kết nối mạng/API.
