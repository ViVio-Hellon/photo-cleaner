import logging

# テスト中のログ出力（警告）を画面に出さない
logging.getLogger().addHandler(logging.NullHandler())
