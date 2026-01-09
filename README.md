# YT2MP3 - Premium YouTube Audio Extractor

Uma aplicação web moderna e elegante para extrair áudio de alta fidelidade de vídeos do YouTube em formato MP3.

## 🚀 Funcionalidades

- **Extração de Alta Qualidade**: Escolha entre 128kbps, 192kbps, 256kbps e 320kbps.
- **Progresso em Tempo Real**: Feedback visual constante sobre o status do download e conversão via SSE.
- **Downloads Retomáveis**: Suporte a interrupção e retomada de downloads (HTTP Range).
- **Cancelamento Ativo**: Botão para interromper a extração/conversão em tempo real.
- **Limites de Container**: Restrição de uso de CPU e Memória definida no Docker Compose.
- **Interface Premium**: Design dark mode, responsivo e com micro-animações.
- **Limpeza Automática**: Arquivos temporários são deletados após 1 hora para garantir a limpeza do servidor sem quebrar downloads em andamento.
- **Configuração via Env Vars**: Totalmente configurável via variáveis de ambiente.
- **Docker Ready**: Pronto para desenvolvimento local e deployment via Docker.

## 🛠️ Tecnologias

- **Backend**: FastAPI (Python), yt-dlp, ffmpeg.
- **Frontend**: Vite, Vanilla JS, Vanilla CSS.
- **DevOps**: Docker, Docker Compose.

## 📦 Como rodar (Docker)

1. Certifique-se de ter o Docker e Docker Compose instalados.
2. Clone o repositório.
3. Copie o arquivo de exemplo de ambiente:
   ```bash
   cp .env.example .env
   ```
4. Suba os containers:
   ```bash
   docker compose up --build
   ```
5. Acesse em `http://localhost:8000`.

## 💻 Desenvolvimento Local

### Backend
1. Navegue até `/backend`.
2. Instale as dependências: `pip install -r requirements.txt`.
3. Certifique-se de ter o `ffmpeg` instalado no seu sistema.
4. Rode o servidor: `python main.py`.

### Frontend
1. Navegue até `/frontend`.
2. Instale as dependências: `npm install`.
3. Inicie o servidor dev: `npm run dev`.
4. Configure `VITE_API_URL` caso o backend não esteja na porta 8000.

## ⚙️ Configurações (.env)

| Variável | Descrição | Padrão |
|----------|-----------|---------|
| PORT | Porta em que a aplicação irá rodar | 8000 |
| DOWNLOAD_DIR| Diretório temporário para processamento | /tmp/downloads |
| VITE_API_URL| URL da API para o frontend (apenas dev) | http://localhost:8000 |

## ⚖️ Licença

Para uso pessoal apenas. Respeite os termos de serviço do YouTube.
