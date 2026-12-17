# 05 · Kiểm tra lời gọi hàm bằng tiếng Việt

Chạy từ thư mục gốc của dự án với Python. Ví dụ dùng câu trả lời có sẵn,
không cần GPU, mạng hay tải mô hình.

```bash
PYTHONPATH=src python examples/case_studies/05_vi_tool_call_starter/run_case_study.py
```

Mỗi dòng trong `baseline.jsonl` và `candidate.jsonl` là một câu hỏi cùng mã
`sample_id`. Eval Lab dùng sáu quy tắc trong `rubric.json` để kiểm tra JSON,
quyết định có gọi hàm hay không, tên hàm, tham số, hai trường bắt buộc
và độ dài từ 1 đến 12 từ tính theo khoảng trắng. Cả bốn câu đều cần gọi hàm.

Forge Impact ghép các câu theo mã. Bản gốc đạt 1/4 câu. Bản mới đạt 4/4.
Thử đổi thành phố trong phần `output` của bản mới rồi chạy lại để xem số câu
đạt thay đổi thế nào.

Kết quả `INCONCLUSIVE` nghĩa là chưa đủ bằng chứng để phát hành. Chỉ có bốn
câu, chưa xác minh dữ liệu huấn luyện và các câu trả lời do ví dụ cung cấp.
Tệp GGUF giả chỉ dùng để phân biệt hai bản trong thư mục tạm, được dọn sau khi chạy.
