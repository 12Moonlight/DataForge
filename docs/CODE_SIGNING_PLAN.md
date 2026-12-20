# DF-012 · Code signing plan / Kế hoạch ký mã

**No certificates purchased and no automatic release changes made.**
Chưa mua chứng chỉ và chưa thay đổi quy trình phát hành tự động.

## Options / Lựa chọn

Estimates in USD per year. Before purchase, the owner must verify current quotes, eligibility, taxes, key storage and usage fees.
Chi phí ước tính bằng USD mỗi năm. Trước khi mua, chủ dự án phải xác nhận giá, điều kiện đăng ký, thuế, phí lưu khóa và phí sử dụng.

| Platform / Nền tảng | Estimate / Ước tính | Decision / Cách chọn |
| --- | ---: | --- |
| macOS · Apple Developer ID + Notarization | 99 | Sign nested binaries and app with hardened runtime and timestamp. Submit the final DMG to Apple and staple the accepted ticket. / Ký tệp thực thi bên trong rồi ký ứng dụng, bật bảo vệ khi chạy và gắn dấu thời gian. Gửi DMG cho Apple kiểm tra và đính kèm phiếu chấp thuận. |
| Windows · Authenticode OV | 129+ | Organization validation. Budget separately for hardware or managed keys. / Xác minh tổ chức. Tính thêm phí thiết bị hoặc dịch vụ giữ khóa. |
| Windows · Authenticode EV | 349+ | Extended identity checks. Choose if a customer requires EV. / Xác minh danh tính mở rộng. Chọn khi khách hàng yêu cầu EV. |
| Windows · Azure Trusted Signing (Artifact Signing) | 120 Basic / 1,200 Premium | Managed signing. Check regional eligibility and monthly quotas first. / Dịch vụ quản lý khóa và ký mã. Kiểm tra khu vực hỗ trợ và hạn mức tháng trước. |

For Windows, pilot Basic if eligible, otherwise price OV including key custody. Timestamp the signed executable, sidecar and installer. Keep signing rights separate from build access and require owner approval for release.

Với Windows, thử Basic nếu đủ điều kiện, nếu không thì so giá OV gồm phí giữ khóa. Ký và gắn dấu thời gian cho ứng dụng, chương trình phụ và bộ cài. Tách quyền ký khỏi quyền tạo bản dựng. Chủ dự án duyệt trước khi phát hành.

## Clean-machine checklist / Kiểm tra trên máy sạch

- [ ] Use a fresh VM with default trust settings. Download the final artifacts as a user would. / Dùng máy ảo mới với thiết lập tin cậy mặc định. Tải bản cuối như người dùng.
- [ ] Verify the Minisign signature on `SHA256SUMS` with an independently pinned public key. Check SLSA provenance against the expected builder, source revision and artifact digest. / Dùng khóa công khai đã xác minh riêng để kiểm chữ ký Minisign của `SHA256SUMS`. Đối chiếu bằng chứng nguồn gốc SLSA với hệ thống dựng, phiên bản mã nguồn và mã băm tệp.
- [ ] Compare final bytes with `SHA256SUMS` using `shasum -a 256 DataForge.dmg` or `Get-FileHash DataForge.exe -Algorithm SHA256`. / So mã băm của từng tệp tải về với danh sách đã xác minh.
- [ ] macOS — `xcrun stapler validate DataForge.dmg`, then mount and check `codesign --verify --deep --strict --verbose=2 DataForge.app` and `spctl --assess --type execute --verbose=4 DataForge.app`. Expect acceptance and the approved Developer ID. / Kiểm phiếu Apple, mở ảnh đĩa, kiểm chữ ký và xác nhận Gatekeeper chấp nhận đúng nhà phát triển.
- [ ] Windows — `signtool verify /pa /all /v DataForge.exe`. Repeat for MSI and installed binaries. Confirm publisher, trusted chain and timestamp. / Kiểm cả bộ cài MSI và tệp đã cài. Xác nhận nhà phát hành, chuỗi chứng chỉ và dấu thời gian.
- [ ] Stop on any mismatch or missing evidence. Only after verification, test install and first launch without bypassing OS warnings. / Dừng nếu thiếu bằng chứng hoặc có sai lệch. Chỉ sau khi đạt mới thử cài và mở lần đầu, không bỏ qua cảnh báo hệ điều hành.
