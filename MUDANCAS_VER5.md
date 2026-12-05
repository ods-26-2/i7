# ParkFlow · VER-5: diferenças em relação à arquitetura 6c

> Leia este documento antes do `README.md`. Ele resume, em poucos minutos, onde a nossa build (A8 + I7) **difere da arquitetura 6c e da Especificação de interfaces 1.0**, e como usar os arquivos.

**Squad VER-5:** Gabriel Vaz Bernardini Ferreira, Rebeca Martins Guimarães, Miguel de Assis Viveiros e Nicolas Rafael Mendonça Teles.

---

## 1. Escopo

A build é de **controle de acesso veicular por placa em condomínios e empresas**. O I7 lê a placa e publica `ods.i7.plate_read`; o A8 consome o evento, confere o cadastro e decide se libera.

| Na 6c (A8 · Estacionamento — vagas) | Na build VER-5 |
|---|---|
| Reserva por evento | **Não será feita** |
| Tarifa e pagamento | **Não será feita** |
| Mapa de vagas (artefato ZONES, uma zona por vaga) | **Não será feito**; item 20 da Especificação (ZONES e RULES) não se aplica |
| Ocupação de vagas (`ods.s1.zone_occupancy`) | **Não se aplica**; item 15 da Especificação |
| Referencial da instalação e cadastro multi-câmera (CALIBRATION de I3) | **Removido**, junto com as dependências do A8 em S1, CALIBRATION e ZONES (capacidades exclusivas de estacionamento) |
| Regra de entrada: vaga livre + reserva válida | **Substituída** por: veículo cadastrado na empresa do portão ou convidado dentro do período (§2) |
| Cadeia da 6c para o A8 (I1, I2, I3, S1, S2, S4, S5; I6 opcional) | **Não consumida.** O A8 consome só `ods.i7.plate_read`: entrada, saída e empresa vêm do `source_id` (§2), a repetição da mesma placa é tratada dentro do I7 (§4) e não há evidência (S4), métricas (S5) nem regras/eventos (S2). O I7 lê os quadros direto (P4, vídeo ou imagens), sem I1/I2 |

## 2. Entrada e saída

Na 6c, o I7 não informa se o veículo entra ou sai: o A8 decide a partir do `source_id` da leitura e das zonas de S1. **Mantivemos o princípio** (o I7 não publica movimento), mas **não usamos o S1 de forma alguma**. O A8 decide **somente pelo `source_id`** (o `SOURCE_ID` do `.env` do I7), que também diz a empresa/condomínio do portão:

| `source_id` | Cancela | Regra |
|---|---|---|
| `<CNPJ>/cam-entrada` (ex.: `12345678000190/cam-entrada`) | entrada da empresa desse CNPJ | veículo cadastrado **nessa empresa** ou convidado dela no período |
| `<CNPJ>/cam-saida` | saída da empresa desse CNPJ | qualquer placa válida com confiança >= 0,9, sem consultar o banco |
| `cam-entrada` / `cam-saida` | entrada / saída sem empresa ("genérica") | formato antigo, mantido por compatibilidade, para não gerar erros na semana de testes de homologação (a build `inf_a8` da Jetson publica `cam-entrada`): a entrada procura a placa em qualquer empresa |

Só esses nomes são aceitos, sem variações: um nome fora do padrão nunca vira saída. Detalhes em `docs/kafka.md` e `docs/cancela.md` do A8.

## 3. Cancela (não existe na 6c)

A 6c não tem o componente que abre e fecha a cancela. Criamos um acionamento **genérico e simulado** dentro do A8:

- Só a leitura **liberada** aciona a cancela.
- Fecha sozinha **10 s** depois de abrir.
- Mesma placa na mesma câmera: não abre de novo em **30 s**.
- Evento com mais de **30 s** de atraso não abre nada.
- A cancela simulada só **escreve no log** (ex.: `[CANCELA] cancela de entrada da empresa <nome> foi aberta`).

**Decisões de escopo da equipe** (não são pendências):

- **Cancela real:** fica simulada. A 6c não tem contrato de atuador de cancela, e não há equipamento. A interface para um driver real está pronta no A8 (`CANCELA_DRIVER`, `docs/cancela.md`).
- **Registro de acessos:** o A8 grava cada decisão (retenção de 30 dias) e mostra um relatório de acessos para a empresa/condomínio e para os administradores, com a imagem da leitura enviada pelo I7 (retenção de 7 dias, com limite de 2 GB: as mais antigas saem primeiro; envio opcional, ver §5), e uma tela de Estatísticas. Leitura de câmera sem CNPJ no `source_id` (`cam-entrada` / `cam-saida`, §2) não aparece em nenhum relatório; o formato antigo continua aceito pela cancela, por compatibilidade.
- **Conferência manual de `baixa_confianca`:** não existe. Leitura abaixo de 0,9 não libera; no vídeo e no P4, o I7 nem a publica (§4).
- **Imagens Docker:** o backend e o frontend rodam sem root (usuário `node`).

## 4. Payload do I7: 6c × nossa build

O **tópico** (`ods.i7.plate_read`), o **esquema** e a **`schema_version` 1.0** são os da 6c. O payload tem os mesmos campos e tipos da 6c; mudam o **significado** de alguns e a **origem** de outros:

| Campo | Na 6c | Na nossa build |
|---|---|---|
| `confidence` | Confiança global | **Menor** confiança entre os 7 caracteres (foi a medida que melhor separou leituras certas de erradas) |
| `character_confidences` | 7 valores, um por posição | Igual: 7 valores, na ordem da placa final |
| `uncertain` | `true` quando a validação de formato **corrigiu ou rejeitou** algum caractere | `true` quando a **menor confiança** fica abaixo de `LIMIAR_INCERTEZA` (padrão 0.9). **Ainda não marcamos correções do formato**; leituras com formato inválido são rejeitadas e **não geram evento** |
| `detection_id` | Detecção de **veículo** do I1 à qual a placa pertence (opcional, quando o I1 está na build) | Sem I1 na build: é só o **índice da placa no quadro** (0, 1, 2…). Passa a ter o sentido da 6c quando houver acompanhamento/votação |
| `class` | Vocabulário do I1 (`car`, `motorcycle`) | Mesmos valores, **inferidos** pelo número de linhas da placa (1 = `car`, 2 = `motorcycle`) |
| `frame_index` | Quadro do stream `ods.p4.frame` | Com o P4 (`--p4`): o **`frame_id` do P4**, como na 6c. Com vídeo (`--video`): o número do quadro no arquivo. Com pasta de imagens: a posição da imagem na pasta |
| `bbox` | Placa no quadro de P4 | Placa no quadro de entrada (P4, vídeo ou imagem), em pixels |
| `license_plate`, `plate_layout` | 7 caracteres; `OLD_BR` ou `MERCOSUL` | Iguais |

Diferenças no envelope e na origem dos dados:

- `artifact_version`: a 6c exemplifica `lpr-br-2.1.0`; usamos `<detector>+<modelo de OCR>` (configurável por `ARTIFACT_VERSION`). Com `DETECTOR=p2`, a parte do detector é a versão que o P2 informa (`app-plates-1.0.0-fp32` na CPU, `-fp16` na Jetson); com `DETECTOR=ultralytics` (padrão), é o nome da pasta do `best.pt`. O OCR (`cct-s-v2-global`) não está no registro de B5 e não passa pelo P2.
- `occurred_at`: **campo acrescentado ao envelope**, que não consta na 6c (ela usa `captured_at` e `published_at`). O guia do Kafka B2 o lista como campo **obrigatório** (`CAMPOS_OBRIGATORIOS`), e um consumidor no padrão do guia descarta a mensagem sem ele. Para o I7 é o mesmo instante de `captured_at` (quando o veículo foi visto), então os dois têm o mesmo valor. O `schema_version` continua `1.0`, pois o payload segue a 6c.
- `session_id`: com o P4 (`--p4`), é o `session_id` da sessão do P4, lido do cabeçalho de cada quadro (como na 6c). Com vídeo ou imagens, o I7 cria uma sessão por execução. O I7 não consome nem publica `ods.session.started`.
- **Entrada:** com `--p4`, o I7 lê os quadros da **memória compartilhada do P4** (socket local em `/tmp`, protocolo `P4R1`), que é por onde o P4 entrega os pixels; o tópico `ods.p4.frame` só tem metadados e não é consumido. Por isso o I7 precisa rodar na mesma máquina do P4 (a Jetson; ver `RODAR_NA_JETSON.md`). Também lê **imagens ou vídeos do disco**, para testes. No vídeo e no P4, o I7 processa alguns quadros por segundo e, para não publicar a mesma placa dezenas de vezes, só publica leituras com confiança mínima >= 0,9 e não repete a mesma placa dentro de 10 s (tempo do vídeo). Isso não está na 6c, que prevê o acompanhamento do veículo entre quadros; fazemos tudo dentro do I7, sem consumir outros componentes.
- **P2 e B5:** na 6c o modelo vem do registro de B5 e é carregado pela biblioteca P2. O pacote `app-plates` 1.0.0 (B5/MOD-1) já está no projeto e é o detector recomendado no `.env.example` (`DETECTOR=p2`); o `best.pt` pela ultralytics continua disponível (`DETECTOR=ultralytics`) e os dois arquivos de pesos são idênticos (mesmo SHA-256). Em 200 imagens, os dois acertaram 167 (83,5%), e o P2 foi mais rápido (1 min 55 s contra 3 min 59 s). Na Jetson, o P2 compila o mesmo pacote em TensorRT FP16; aqui, no Docker, roda em CPU. Não consumimos ainda o aviso `ods.artifact.published`: a versão é fixada na construção da imagem.
- Como na 6c, o I7 **não grava evidência própria**.

Do lado do A8, o `uncertain` **ainda não é usado**: a decisão usa a `confidence` (mínimo 0,9), que dá o mesmo resultado hoje.

## 5. Como usar os arquivos

### Lado I7 (leitura de placas)

1. Copie `.env.example` para `.env` e ajuste os caminhos. O `.env` **não vai para o git**.
2. Teste sem broker: `PUBLICACAO_MODO=arquivo` e rode `python scripts/aplicacaoModelov5-fast+rodosol.py -n 2`. Os eventos ficam em `saidas/<pasta>/eventos.jsonl`.
   Com vídeo: `python scripts/aplicacaoModelov5-fast+rodosol.py --video videos/portao.mp4` (trecho opcional com `--inicio 1:30 --fim 2:10`). Para baixar um vídeo: `python scripts/baixar_video.py "<link>" --nome portao`. Detalhes no `README.md`, seção "Vídeo".
3. Para publicar de verdade: `PUBLICACAO_MODO=kafka` e, na primeira vez, `python scripts/publicador_eventos.py --criar-topico`.
4. Para conferir o que chegou ao broker: `python scripts/consumidor_teste.py --max 60`. Opções: `--novas` (só o que ainda não leu; grava a posição num `group.id` próprio) e `--ao-vivo` (só o que chegar com ele ligado). Nenhuma usa o `group.id` do A8.
5. Broker: na homologação é o **Kafka da nuvem** (`KAFKA_BROKER=34.66.235.91:9093`, padrão do `.env.example`), sem ponte. O broker local da Jetson só serve para testes (ponte `socat`; `README.md`, seção "Acesso ao broker da Jetson").
6. Câmera: `SOURCE_ID=<CNPJ>/cam-entrada` ou `<CNPJ>/cam-saida` (§2); `cam-entrada` sem CNPJ continua aceito, por compatibilidade, para não gerar erros na semana de testes de homologação.
7. Imagens no relatório de acessos do A8 (opcional, só com `PUBLICACAO_MODO=kafka` e `SOURCE_ID` com CNPJ, item 6): `MOSAICO_ENVIO_URL` (endereço do A8, ex.: `http://34.95.227.33:3000`; vazio = desligado) e `MOSAICO_TOKEN` (o mesmo do `backend/.env` do A8); `MOSAICO_ENVIO_LARGURA_MAX` (padrão 960) e `MOSAICO_ENVIO_QUALIDADE` (padrão 75) ajustam o JPEG. A cada placa publicada, o I7 envia o mosaico do quadro em segundo plano (`POST /api/mosaicos/<message_id>`); o envio nunca atrasa nem impede a publicação. O A8 guarda as imagens por 7 dias (até 2 GB) e não mostra no relatório leituras sem CNPJ: com `cam-entrada`, o I7 continua publicando, mas não envia as imagens (avisa no início com `[MOSAICOS] envio de mosaicos desligado: SOURCE_ID ... sem CNPJ`). Passo a passo em `RODAR_NA_JETSON.md`, seção 8.

> O broker é **temporário e compartilhado** por todas as squads. Use sempre `-n` pequeno (ou um trecho curto de vídeo) e não deixe processos rodando em laço.

### Lado A8 (aplicação)

1. No `backend/.env`: `KAFKA_ATIVO=true` (o consumidor fica desligado por padrão).
2. Suba com `docker compose up -d --build backend`. O `--build` é necessário, porque a imagem guarda uma cópia do código.
3. Acompanhe o log do backend (`docker logs -f --tail 20 a8-backend`): cada leitura mostra a câmera e a decisão (liberado, negado ou baixa confiança) e, se liberada, `[CANCELA] cancela de ... foi aberta` e, 10 s depois, `foi fechada`.
4. Testes: `npm test` em `backend/` (46 testes).

Rodando um A8 local ao mesmo tempo que o da nuvem, use outro `KAFKA_GROUP_ID` (ex.: `A8-acesso-local`); com o mesmo, os dois dividem as mensagens.

Variáveis do A8: `KAFKA_ATIVO`, `KAFKA_BROKER`, `KAFKA_TOPICO`, `KAFKA_GROUP_ID`, `CANCELA_FECHAR_APOS_SEGUNDOS`, `CANCELA_JANELA_REPETICAO_SEGUNDOS`, `CANCELA_IDADE_MAXIMA_SEGUNDOS`. Detalhes em `docs/kafka.md` e `docs/cancela.md`.

## 6. Pendências

- Ler as câmeras físicas na Jetson com o `--p4` e conferir as cores (`P4_BAYER`); depende da câmera do P4 (SIS-2), que ainda não funciona. O I7 já roda na Jetson pela build `inf_a8` do P3 (vídeo em laço, detector na GPU com TensorRT FP16, aceite 5/0/0 no Kafka da nuvem em 28/11). Passo a passo do `--p4` em `RODAR_NA_JETSON.md`.
- Confirmar o `DETECTOR=p2` nas 800 imagens (a comparação feita foi com 200). O OCR continua fora do P2, por decisão do squad.
- Fazer o `uncertain` também marcar caracteres corrigidos pela validação de formato (como na 6c).
- Acompanhar a mesma placa entre frames (votação) e dar ao `detection_id` o sentido da 6c. Hoje, no vídeo, leituras diferentes do mesmo carro (ex.: `OVK7900` e `OVK79O0`) contam como placas diferentes; a confiança mínima de 0,9 reduz, mas não elimina, esse caso.
- Medir `NMS_ENTRE_CLASSES=sim` (recomendado no `.env.example`) nas 800 imagens.
- Placas coloridas (comerciais, oficiais etc.) podem não ser detectadas: o detector foi treinado quase só com placas cinza e Mercosul de carro particular.
- Só para testes no Kafka local da Jetson: pedir a correção do `advertised.listeners` (hoje anuncia `localhost:9092`), o que dispensa a ponte `socat`.
- Trocar o broker temporário por um broker local.