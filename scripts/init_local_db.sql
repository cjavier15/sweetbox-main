CREATE DATABASE IF NOT EXISTS sweetbox_db
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

CREATE USER IF NOT EXISTS 'sweetbox_user'@'localhost' IDENTIFIED BY 'SweetBoxLocal2026!';
CREATE USER IF NOT EXISTS 'sweetbox_user'@'127.0.0.1' IDENTIFIED BY 'SweetBoxLocal2026!';

GRANT ALL PRIVILEGES ON sweetbox_db.* TO 'sweetbox_user'@'localhost';
GRANT ALL PRIVILEGES ON sweetbox_db.* TO 'sweetbox_user'@'127.0.0.1';

-- Allow Django's test runner (`python manage.py test`) to create/drop its test DB
GRANT ALL PRIVILEGES ON test_sweetbox_db.* TO 'sweetbox_user'@'localhost';
GRANT ALL PRIVILEGES ON test_sweetbox_db.* TO 'sweetbox_user'@'127.0.0.1';

FLUSH PRIVILEGES;
