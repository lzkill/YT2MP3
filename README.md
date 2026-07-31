# YT2MP3 - Premium YouTube Audio Extractor

Uma aplicação web moderna e elegante para extrair áudio de alta fidelidade do YouTube e do YouTube Music em formato MP3 — de vídeos avulsos a playlists e álbuns inteiros.

## 🚀 Funcionalidades

- **Vídeos, Playlists e Álbuns**: Cole a URL de um vídeo, de uma playlist do YouTube ou de um álbum do YouTube Music.
- **Fila de Downloads**: Adicione quantas URLs quiser; elas são extraídas uma a uma, automaticamente, sem intervenção.
- **Pasta de Destino**: Escolha uma pasta local e os MP3s são gravados direto nela, sem ZIP e sem descompactar.
- **Metadados e Capa**: Título, artista, álbum, número da faixa e capa embutidos em cada MP3.
- **Progresso na Fila**: Cada URL mostra seu próprio status e progresso, via SSE.
- **Tolerância a Falhas**: Uma faixa indisponível não interrompe o restante do álbum.
- **Extração de Alta Qualidade**: Escolha entre 128kbps, 192kbps, 256kbps e 320kbps.
- **Downloads Retomáveis**: Suporte a interrupção e retomada de downloads (HTTP Range).
- **Remoção da Fila**: Tirar uma URL da fila cancela a extração dela sem afetar as demais.
- **Limites de Container**: Restrição de uso de CPU e Memória definida no Docker Compose.
- **Interface Premium**: Design dark mode, responsivo e com micro-animações.
- **Limpeza Automática**: Arquivos temporários são deletados após 1 hora para garantir a limpeza do servidor sem quebrar downloads em andamento.
- **Configuração via Env Vars**: Totalmente configurável via variáveis de ambiente.
- **Docker Ready**: Pronto para desenvolvimento local e deployment via Docker.

## 🎵 Playlists e álbuns

Cole qualquer um destes formatos:

| Tipo | Exemplo |
|------|---------|
| Vídeo | `youtube.com/watch?v=VIDEO_ID` |
| Playlist | `youtube.com/playlist?list=PLAYLIST_ID` |
| Álbum (YT Music) | `music.youtube.com/playlist?list=OLAK5uy_...` |
| Vídeo dentro de playlist | `youtube.com/watch?v=VIDEO_ID&list=PLAYLIST_ID` |

A aplicação identifica o tipo automaticamente. Playlists acima de `MAX_PLAYLIST_ITEMS` são cortadas, e a interface avisa quantas faixas serão baixadas.

Ao final, um álbum é gravado na pasta de destino dentro de uma subpasta própria, com
as faixas nomeadas como `01 - Título.mp3`. Um vídeo avulso vai solto na raiz do destino.

### Pasta de destino

O botão **Destination** abre o seletor de pastas do sistema (File System Access API,
disponível em Chrome e Edge — Firefox e Safari ainda não a implementam). A escolha é
lembrada entre recargas; quando o navegador expira a permissão, a pasta continua
visível com um botão **Reconnect** de um clique.

Cada item termina gravado direto na pasta escolhida, sem ZIP. Enquanto não houver
pasta escolhida a fila continua processando normalmente — os arquivos aguardam no
servidor e são gravados assim que você escolher o destino.

### Nome da pasta do álbum

Quando é possível identificar o artista, a pasta recebe o nome `Artista - Álbum`
(ex.: `Daft Punk - Discovery`). O artista é deduzido do canal das faixas, e só
é usado quando a lista é realmente um lançamento — álbuns do YouTube Music
(`OLAK5uy_...`) ou faixas vindas de canais automáticos `- Topic`. Uma playlist
montada por um usuário mantém apenas o próprio título, já que ali o canal que
subiu os vídeos não é o artista. Sufixos como `- Topic` e `VEVO` são removidos, e
o prefixo `Album - ` que o YouTube Music adiciona a alguns títulos também.

A tag ID3 `album` continua guardando só o nome do álbum, sem o artista, para não
atrapalhar a organização em players de música.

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
4. Instale um runtime JavaScript (`deno` ou `node`). O YouTube exige resolver
   desafios em JS; sem isso o yt-dlp avisa
   `No supported JavaScript runtime could be found` e algumas faixas ficam sem
   formatos disponíveis. A imagem Docker já inclui o `deno`.
5. Rode o servidor: `python main.py`.

> **Atenção à versão do yt-dlp.** O YouTube muda a extração com frequência e
> versões antigas quebram com `No video formats found` ou HTTP 403. Se os
> downloads falharem, atualize primeiro:
> `pip install -U yt-dlp`.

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
| MAX_PLAYLIST_ITEMS | Máximo de faixas baixadas por playlist/álbum | 100 |
| FILE_TTL_SECONDS | Segundos até os arquivos de uma tarefa serem apagados | 3600 |

## 🔌 API

| Método | Rota | Descrição |
|--------|------|-----------|
| POST | `/queue` | Adiciona uma URL à fila. Corpo: `{ url, quality }` |
| GET | `/queue` | Snapshot da fila inteira, com status e progresso de cada item |
| GET | `/queue/stream` | Stream SSE com a fila inteira, atualizada a cada segundo |
| DELETE | `/queue/{item_id}` | Remove o item da fila, cancelando a extração se estiver em andamento |
| GET | `/queue/{item_id}/files` | Lista o que gravar: `{ folder, files: [{ index, name, size }] }` — `folder` é `null` para vídeo avulso |
| GET | `/queue/{item_id}/files/{index}` | Baixa uma faixa específica (`audio/mpeg`, com suporte a HTTP Range) |

## ⚖️ Licença

Para uso pessoal apenas. Respeite os termos de serviço do YouTube.
