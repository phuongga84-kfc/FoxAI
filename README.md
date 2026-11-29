# FoxAI

FoxAI là bot Discord viết bằng Python. Bot trả lời bằng Gemini và có thể tra cứu dữ liệu sinh viên trong MongoDB khi câu hỏi liên quan đến sinh viên.

## Tính năng

- Chỉ trả lời khi được tag hoặc khi người dùng trả lời một tin nhắn của FoxAI.
- Dùng Gemini với model chính, model dự phòng và model dự phòng thứ hai.
- Ghép tên kênh Discord với tên lớp trong MongoDB. Ví dụ `cntt-k4b` khớp với lớp `CNTT K4B`.
- Trước khi đọc dữ liệu sinh viên, Gemini chọn các trường cần thiết. FoxAI chỉ cho phép truy vấn các trường trong schema sinh viên.
- Có thể yêu cầu lọc theo ngày sinh, giới tính hoặc thông tin khác; cũng có thể yêu cầu toàn bộ các trường hồ sơ được hỗ trợ.
- Giới hạn dữ liệu gửi Gemini ở tối đa 300 hồ sơ và 24.000 ký tự JSON. Nếu dữ liệu bị cắt, FoxAI báo cho Gemini rằng kết quả có thể chưa đầy đủ.
- Chia câu trả lời dài thành nhiều tin nhắn Discord.
- Có thể ghi giao dịch và đóng quỹ hàng loạt trong phòng Discord khớp tên lớp.

## Yêu cầu

- Python 3.10 trở lên.
- Bot Discord và token bot.
- Gemini API key cùng các model Gemini mà API key có quyền sử dụng.
- MongoDB có database `foxlabs` hoặc database bạn chỉ định.

## Cài đặt

Chạy lệnh từ thư mục gốc của dự án, nơi có `requirements.txt` và `.env`:

```powershell
python -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Nếu PowerShell không cho kích hoạt môi trường ảo, có thể gọi Python trực tiếp:

```powershell
venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Cấu hình `.env`

Tạo hoặc cập nhật file `.env` ở thư mục gốc:

```env
DISCORD_TOKEN=token_bot_discord
GEMINI_API_KEY=gemini_api_key

GEMINI_MODEL=gemini-3.8-flash-lite
GEMINI_FALLBACK_MODEL=
GEMINI_SECONDARY_MODEL=

MONGODB_URI=mongodb+srv://username:password@cluster-host/
MONGODB_DATABASE=foxlabs
```

Điền tên model dự phòng vào `GEMINI_FALLBACK_MODEL` và `GEMINI_SECONDARY_MODEL` nếu muốn bật các lựa chọn đó. Khi một model lỗi, FoxAI thử model tiếp theo đã cấu hình. Giá trị trống sẽ được bỏ qua; nếu `GEMINI_MODEL` trống, code dùng mặc định `gemini-3.8-flash-lite`.

Không ghi thông tin đăng nhập thật vào README, không gửi chúng trong Discord và không commit file `.env` lên Git.

## Cấu hình Discord

Trong Discord Developer Portal, bật **Message Content Intent** cho bot. Bot cũng cần quyền đọc tin nhắn và gửi tin nhắn trong các kênh sử dụng.

## Chạy bot

```powershell
python src/main.py
```

Khi Discord báo bot online, terminal sẽ in trạng thái kết nối MongoDB. Nếu ping database thất bại, terminal in loại lỗi; bot thử lại ở lần Discord gọi sự kiện online tiếp theo.

## Cách tra cứu sinh viên

Website FoxLabs hiện lưu lớp trong collection `classrooms` và sinh viên trong collection `students`:

- `classrooms`: trường `name` và `_id` của lớp.
- `students`: trường `classId` tham chiếu tới `_id` lớp.
- Các trường hồ sơ được FoxAI hỗ trợ: `studentCode`, `fullName`, `dateOfBirth`, `address`, `phone`, `email`, `gender`, `ethnicity`, `position`.

Tên kênh được so khớp với tên lớp sau khi chuyển chữ thường và bỏ dấu cách, dấu gạch nối cùng ký tự đặc biệt. Ví dụ `cntt-k4b`, `CNTT K4B` và `cntt_k4b` cùng chuẩn hóa thành `cnttk4b`.

Ví dụ trong kênh `cntt-k4b`, người dùng có thể tag bot và hỏi:

- `Liệt kê tên sinh viên` — chỉ cần trường họ tên.
- `Tìm sinh viên có ngày sinh sau 01/01/2005` — cần họ tên và ngày sinh.
- `Cho xem toàn bộ thông tin sinh viên` — truy vấn các trường hồ sơ được hỗ trợ.

Gemini nhận câu hỏi cùng dữ liệu đã truy vấn để lọc hoặc trình bày kết quả. Nếu lớp không khớp tên kênh, bot sẽ báo không tìm thấy lớp.

## Cấu trúc chính

```text
src/
├── commands/       # Lệnh Discord
├── config/         # Cấu hình và system instruction
├── events/         # Sự kiện bot online và tin nhắn
└── services/       # Kết nối database, Gemini và chat
```

## Lưu ý dữ liệu

MongoDB có thể chứa thông tin cá nhân của sinh viên. Giới hạn tài khoản bot trong đúng database cần thiết và chỉ cho những người phù hợp xem kênh Discord có chức năng tra cứu. Chỉ các trường đã liệt kê trong schema mới được chọn làm projection; `_id` và `classId` không được gửi cho Gemini. Nếu không bật thao tác quỹ bên dưới, có thể dùng tài khoản chỉ đọc.

### Thao tác quỹ qua Discord

FoxAI dùng lại `MONGODB_URI` và `MONGODB_DATABASE` ở trên. Tài khoản MongoDB cấu hình cho bot cần quyền đọc và ghi trên database `foxlabs`, gồm các collection `classrooms`, `funds`, `fund_rounds`, `fund_payments` và `fund_transactions`. Không cấp quyền quản trị toàn cluster cho bot. FoxAI dùng UTC+7 cố định để xử lý thời gian Việt Nam, không cần cài dữ liệu timezone hệ thống.

Trong phòng máy chủ Discord có tên khớp duy nhất với lớp trên website, thành viên có thể tag FoxAI hoặc trả lời tin nhắn của bot để:

- Hỏi các quỹ hiện có hoặc danh sách sinh viên chưa đóng. Nếu không nêu quỹ/đợt, bot liệt kê các khoản còn thiếu trong mọi quỹ và đợt của lớp đó.
- Yêu cầu thêm khoản thu/chi. FoxAI sẽ hỏi trường còn thiếu, hiện lại quỹ, loại, số tiền, nội dung và thời gian, rồi chờ người yêu cầu trả lời `xác nhận` hoặc `hủy`.
- Yêu cầu đóng quỹ cho các mã sinh viên hoặc họ tên cụ thể trong một đợt. FoxAI hiện danh sách và số tiền trước; chỉ những người còn chưa đóng được cập nhật.

Tên quỹ và tên đợt phải được nêu rõ. Tên sinh viên cần khớp duy nhất; nếu tên trùng thì dùng mã sinh viên. Xác nhận chỉ có hiệu lực trong 5 phút, ở đúng phòng và từ chính người đã yêu cầu. Bot không tạo/xóa quỹ hoặc đợt, không có chức năng xóa giao dịch, và không tự đóng cả lớp khi chưa có danh sách cụ thể.

Các giao dịch AI được lưu ngay trong `fund_transactions`, với `actorSource: "FOXAI"`, `externalActorId` là Discord user ID, cùng tên người thao tác trong `actorName` và `approverName`. Các giao dịch phát sinh từ trạng thái đóng quỹ giữ `sourcePaymentId`, nhờ đó việc thử lại thao tác không tạo khoản thu trùng. Các yêu cầu chỉ được nhận trong máy chủ Discord, không nhận qua tin nhắn riêng.
