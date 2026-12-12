# PANDUAN DOCKER & PROOT-DISTRO

Project ini sudah dilengkapi `Dockerfile` dan `docker-compose.yml` agar bisa dijalankan di lingkungan Docker (termasuk di dalam proot-distro Termux).

## Cara Menjalankan

1. **Salin dan sesuaikan konfigurasi env:**
   ```bash
   cp .env.example .env
   # Edit .env dan pastikan DATABASE_URL mengarah ke database serverless/eksternal (misal: Neon / Supabase)
   nano .env
   ```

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
