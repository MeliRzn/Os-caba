# ElfarisBridge · Endstone

Plugin Python para Endstone 0.11.x que conecta o chat do Minecraft Bedrock ao grupo WhatsApp vinculado à Elfaris.

## Recursos
- Chat bidirecional Minecraft ↔ WhatsApp.
- Entrada e saída de jogadores.
- Execução remota de comandos válidos do servidor, com retorno ao grupo.
- Controle de acesso validado pela Elfaris: dono do bot ou administrador do grupo.
- Pareamento por código temporário e credencial permanente salva localmente.
- Reconexão automática, heartbeat, fila limitada e deduplicação.
- Companheira autônoma experimental controlada pela IA da Elfaris. Nesta versão, ela aparece como um Allay chamado Elfaris, acompanha, permanece perto e recua. Ainda não minera, coleta, constrói ou combate.

## Requisitos
- Python 3.11+
- Endstone 0.11.x (alvo: 0.11.18)
- Elfaris online com o endpoint WebSocket `/minecraft` disponível.

## Build
Na raiz do repositório:
```bash
python -m pip install --upgrade build hatchling
python -m compileall -q src
python -m build --wheel
```
A wheel será criada em `dist/`. Copie o arquivo `.whl` para a pasta `plugins/` do servidor Endstone. Não extraia a wheel.

## Configuração
O plugin cria seu `config.toml`. Exemplo:
```toml
url = "ws://br-01.lagoshost.com.br:4035/minecraft"
pairing_code = "CODIGO_RECEBIDO_NO_PRIVADO"
```
Mantenha a URL WebSocket da Elfaris na porta 4035. Após o pareamento, o plugin salva a credencial permanente em `bridge-token`; não compartilhe esse arquivo.

## Comandos no WhatsApp
- `minecraft parear`
- `minecraft status`
- `minecraft desvincular`
- `mc ajuda`
- `mc executar time set day`
- `mc companheira on`
- `mc companheira status`
- `mc companheira off`

Comandos remotos são autorizados pela Elfaris antes de chegar ao servidor: somente dono do bot e administradores do grupo.

## Rede
- Porta do jogo Bedrock: `4021`.
- WebSocket da Elfaris: `4035/minecraft`.
A porta 4021 não é usada pela ponte. Sem TLS (`ws://`), o tráfego não é criptografado; para produção, prefira `wss://` atrás de proxy TLS.

## GitHub Actions
A cada push na `main`, o workflow valida a sintaxe Python, gera a wheel e verifica a integridade do pacote. O artefato fica disponível por 30 dias.

## Limitações da companheira
A companheira é experimental e usa uma entidade NPC Allay, não uma segunda conta/jogadora Bedrock. O comportamento atual cobre presença, acompanhamento, permanência e recuo. Navegação real, mineração, inventário, construção e combate ainda não estão implementados.
