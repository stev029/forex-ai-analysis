# PANDUAN DOCKER & PROOT-DISTRO

Project ini sudah dilengkapi `Dockerfile` dan `docker-compose.yml` agar bisa dijalankan di lingkungan Docker (termasuk di dalam proot-distro Termux).

## Cara Menjalankan

1. **Salin dan sesuaikan konfigurasi env:**
   ```bash
   cp .env.example .env
   # Edit .env sesuai API key LLM dan Telegram bot Anda
   nano .env
   ```
   *(Catatan: Jika menggunakan Docker Compose, pastikan `DATABASE_URL` mengarah ke service postgres, misal: `postgresql://postgres:password@postgres:5432/forex_agents`)*

2. **Jalankan dengan Docker Compose:**
   ```bash
   docker compose up --build -d
   ```

3. **Melihat Log:**
   ```bash
   docker compose logs -f
   ```

4. **Menghentikan Bot:**
   ```bash
   docker compose down
   ```
