"""Built-in Deal & Sale hunting presets for 1-tap toggle inside the Deal Hub."""

from dataclasses import dataclass

from app.models.schemas import WatchItemRecord


@dataclass(frozen=True, slots=True)
class DealPreset:
    """Pre-configured Deal & Sale watch template bound to the Deal topic."""

    slug: str
    button_label: str
    name: str
    description: str
    exclude_rules: str


DEAL_PRESETS: tuple[DealPreset, ...] = (
    DealPreset(
        slug="deal_software",
        button_label="💻 App & SaaS Bản quyền Free/Rẻ",
        name="Deal App & Phần mềm Bản quyền",
        description=(
            "Phần mềm bản quyền Windows, macOS, iOS, Android, công cụ lập trình, SaaS "
            "đang giveaway miễn phí 100%, lifetime deal hoặc giảm giá sâu từ 50% trở lên"
        ),
        exclude_rules="Bỏ qua phần mềm crack, game rác quảng cáo, giảm giá nhỏ lẻ dưới 30%",
    ),
    DealPreset(
        slug="deal_apple_tech",
        button_label="🎧 Đồ Apple & Phụ kiện Tech sập sàn",
        name="Deal Apple & Phụ kiện Công nghệ",
        description=(
            "MacBook, iPad, AirPods, tai nghe Sony/Bose, sạc cáp Anker/Ugreen, ổ cứng SSD NVMe, "
            "màn hình máy tính giảm giá sâu kỷ lục hoặc sập sàn"
        ),
        exclude_rules="Bỏ qua ốp lưng rẻ tiền, phụ kiện vô danh hoặc mức giảm nhẹ dưới 20%",
    ),
    DealPreset(
        slug="deal_domain_hosting",
        button_label="🌐 Tên miền, Hosting & Cloud Coupon",
        name="Deal Tên miền & Hosting",
        description=(
            "Khuyến mãi tên miền .com, .net, .io, .ai, .dev giá rẻ năm đầu, coupon hosting, "
            "email tên miền, Cloudflare/DigitalOcean/AWS/Vultr promo code"
        ),
        exclude_rules="Bỏ qua bài PR dịch vụ giá gốc không có mã giảm giá cụ thể",
    ),
    DealPreset(
        slug="deal_edu_courses",
        button_label="📚 Khóa học IT/AI & Tài khoản Edu Free",
        name="Deal Khóa học & Tài khoản Học tập",
        description=(
            "Coupon miễn phí 100% Udemy mảng lập trình/AI/Data, GitHub Student Pack, "
            "JetBrains, Coursera, DataCamp miễn phí hoặc ưu đãi lớn"
        ),
        exclude_rules="Bỏ qua khóa học làm giàu lùa gà, ngoại ngữ sơ cấp không liên quan công nghệ",
    ),
    DealPreset(
        slug="deal_pc_games",
        button_label="🎮 Game Bản quyền AAA Free (Steam/Epic)",
        name="Game Bản quyền Miễn phí",
        description=(
            "Game PC/Console bản quyền trên Steam, Epic Games Store, GOG đang tặng miễn phí "
            "vĩnh viễn 100% (keep forever) hoặc bundle game AAA giá cực rẻ"
        ),
        exclude_rules="Bỏ qua chơi thử cuối tuần (free weekend), vật phẩm in-game nhỏ lẻ",
    ),
    DealPreset(
        slug="deal_vpn_security",
        button_label="🔐 VPN, Password Manager & Bảo mật",
        name="Deal VPN & Bảo mật",
        description=(
            "Khuyến mãi sâu từ 60% hoặc miễn phí bản quyền cho VPN uy tín (Proton, Mullvad, Nord, "
            "Surfshark), trình quản lý mật khẩu (1Password, Bitwarden), AdGuard"
        ),
        exclude_rules="Bỏ qua VPN miễn phí không rõ nguồn gốc hoặc bài review affiliate thông thường",
    ),
)

PRESET_BY_SLUG: dict[str, DealPreset] = {p.slug: p for p in DEAL_PRESETS}


def is_deal_watch(item: WatchItemRecord, deal_thread_id: int | None) -> bool:
    """Return True if a Watchlist item belongs to the Deal & Sale Hub."""
    if item.slug in PRESET_BY_SLUG:
        return True
    if deal_thread_id is not None and item.target_thread_id == deal_thread_id:
        return True
    lower_slug = item.slug.lower()
    lower_name = item.name.lower()
    return any(tok in lower_slug or tok in lower_name for tok in ("deal", "sale"))
