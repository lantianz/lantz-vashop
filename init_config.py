from pathlib import Path
from base64 import urlsafe_b64encode
from secrets import token_bytes, token_urlsafe

path = Path(__file__).resolve().with_name('.env')
try:
    with path.open('x', encoding='utf-8') as config:
        config.write(f'STORE_ENCRYPTION_KEY={urlsafe_b64encode(token_bytes(32)).decode()}\n')
        config.write(f'STORE_ADMIN_TOKEN=vsa_{token_urlsafe(32)}\n')
        config.write('STORE_MAX_ACTIVE_LOGINS=32\n')
except FileExistsError:
    print('已存在 .env，保留现有配置。')
else:
    print('已生成 .env。请妥善保存密钥和管理员令牌。')
