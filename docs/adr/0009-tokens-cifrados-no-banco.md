# ADR-0009: Tokens de terceiros cifrados no banco (AES-256-GCM, chave fora do banco)

**Data**: 2026-12-23
**Status**: Aceito
**Decisores**: Dono do projeto (aprovação em 2026-12-23), MAESTRO, Equipe de Engenharia EmpireMuse

## Contexto

O bot guarda credenciais de terceiros em texto puro: por pessoa, em `global.users`, o `token` do RPC e o `lastfm.sessionkey` (que
publica scrobbles na conta Last.fm da pessoa); e, em `global.global` (documento `youtube_data`), o refresh token do YouTube de cada conta
Google ligada pelo dono. Quem lê o banco (Mongo ou os arquivos do TinyMongo), um dump ou um backup, usa essas credenciais direto.

## Decisão

Esses valores são cifrados na aplicação, dentro de `utils/db.py`, antes de ir ao banco, e decifrados na leitura. O resto do código só vê o
texto puro, e o cache guarda o texto puro, nunca o cifrado.

- **Algoritmo**: AES-256-GCM (`cryptography`, Apache-2.0 OR BSD-3-Clause, PyCA), nonce aleatório de 12 bytes a cada cifra. O dado
  associado (AAD) amarra o valor a banco, coleção, `_id` e campo: um valor copiado para outra pessoa ou outro campo não decifra.
- **Formato**: `enc:v1:<kid>:<base64url(nonce + cifrado + tag)>`. O `kid` são 8 hexadecimais do SHA-256 da chave com rótulo. Sem o prefixo
  `enc:` é legado em texto puro. Uma versão desconhecida nunca é lida como texto puro.
- **Chave**: `EMPIREMUSE_DATA_KEY`, base64 de 32 bytes aleatórios, lida só pelo `config_loader` e validada na subida (mal formada: o bot não
  sobe). `EMPIREMUSE_DATA_KEY_OLD`, opcional, serve só para decifrar durante uma troca de chave.
- **Sem chave**: o bot só sobe sem nenhum token guardado (instalação nova), com um ERROR; aí gravar um token levanta
  `DataKeyMissing`. Com qualquer token no banco (cifrado ou legado), ou sem resposta do banco, **não sobe**. Texto puro nunca mais vai ao
  banco.
- **Chave errada**: com a chave, a subida também **não sobe** se algum valor foi cifrado por uma chave que ela não tem (nem a atual, nem a
  `_OLD`, ou versão desconhecida), ou se uma amostra de até 5 documentos cifrados com uma chave conhecida não decifra. O ERROR conta os
  valores por campo e motivo, nunca o valor. Sem resposta do banco, sobe com um aviso. Recuperação: ver "Valor ilegível que trava a subida".
- **Nunca destruir o que não se lê**: um valor que este processo não decifra (ou qualquer token, sem chave) chega ao código como
  `UnreadableSecret`, uma `str` vazia que carrega o valor cru. Uma gravação sem relação com ele (`last_tracks`, prefixo) devolve o valor ao
  banco como estava. Só um token novo ou um `""` explícito (desligar, apagar dados) o substituem. O log traz o campo e o motivo, nunca o
  dado.
- **Migração**: ela é preguiçosa (todo documento regravado sai cifrado com a chave atual) e há uma passada única, idempotente, numa tarefa
  de fundo na subida, no banco em uso e também no TinyMongo local quando há Mongo (um `global.users` de antes do Mongo não fica em texto
  puro no disco). Essa passada cifra o legado e recifra o que a chave antiga cifrou, em lotes de 200 por ordem de `_id`, só com valores
  fora da chave atual, com pausa entre lotes e teto de 5.000 lotes por subida. Cada troca é condicional (só se o valor ainda é o lido),
  então nunca cria documento, nunca volta atrás de uma gravação feita no meio e nunca recria um documento apagado. O que não decifra fica
  como está. O log traz só contagens.
- **Texto puro só num banco legado (marca de migração)**: cada banco guarda em `global.global` o documento `data_secrets_migrated`, cuja
  prova é um AES-GCM de um rótulo fixo ("migrando" ou "migrado") com AAD do próprio documento: só quem tem a chave a forja. A subida lê a
  marca antes de qualquer leitura de token. É legado (texto puro vale e a passada o cifra) só o banco com a marca "migrando" válida (uma
  passada que parou no teto ou caiu) ou o banco **sem marca e sem nenhum valor cifrado**. A marca "migrando" é gravada antes do primeiro
  valor cifrado e vira "migrado" quando a passada termina sem teto; na troca de chave ela é recifrada com a chave atual. Com a marca
  "migrado", uma marca inválida (forjada, de outra chave, adulterada) ou sem marca e com valor cifrado, texto puro num campo de token
  **nunca** vale, de uma subida para outra: vale vazio, nunca é cifrado, fica no banco como está e a passada o conta como "recusado".
  Sem resposta do banco ao ler a marca, nada é confiado e a passada fica para a próxima subida. Uma marca que esta chave não lê (forjada,
  de outra chave, `_OLD` retirada antes de recifrá-la) gera um WARNING sem valores, nunca é sobrescrita e a passada não roda (nada é
  confiado) até o operador configurar a chave certa. A marca impede forjar uma prova nova, mas **não** impede repor: quem escreve no banco
  pode repor uma marca "migrando" antiga e válida (guardada antes), ou apagar a marca quando não há nada cifrado, e a subida seguinte volta
  a confiar no texto puro plantado. Esse risco residual existe enquanto o modo for `auto`.
- **Modo do texto puro legado** (`EMPIREMUSE_DATA_LEGACY_PLAINTEXT`, lido só pelo `config_loader`, logado na subida): `auto` (padrão) é a
  regra da marca acima; `off` faz o texto puro num campo de token **nunca** valer, diga a marca o que disser, e a passada da subida nunca o
  cifra (só recifra o da chave antiga). Com `off`, quem só escreve no banco, com o bot rodando ou parado, não consegue plantar um token que
  o bot passaria a usar e a cifrar como se fosse da pessoa. Roteiro de implantação: suba com `auto` até o log da migração terminar sem
  "parou no teto" (a marca vira "migrado"), depois configure `off` e suba de novo.
- **Apagamento de dados**: a passada 2 do apagamento (`_recheck_users`) remove de propósito um token ilegível que voltou (um token ilegível
  nunca é uso novo: o membro só grava na chave atual), em vez de ele sumir calado numa cópia JSON.

### Valor ilegível que trava a subida (recuperação)

Um valor cifrado que nenhuma chave configurada lê (chave perdida, valor corrompido) faz a subida recusar, de propósito: subir com a chave
errada destruiria vínculos. Para recuperar:

1. Leia o ERROR da etapa "Chave dos dados": ele conta os valores por campo e motivo, por exemplo `token (chave desconhecida): 1`,
   `lastfm.sessionkey (não confere, na amostra): 1` ou `refresh_tokens (chave desconhecida): 1`. Nenhum valor aparece no log.
2. Se a chave certa existe, configure-a (`EMPIREMUSE_DATA_KEY`, ou a antiga em `EMPIREMUSE_DATA_KEY_OLD`) e suba de novo.
3. Se a chave se perdeu, há dois caminhos:
   - Subir assim mesmo com `EMPIREMUSE_DATA_KEY_ALLOW_UNREADABLE=1` (lida só pelo `config_loader`): o bot sobe com um ERROR que conta os
     valores por campo; eles ficam no banco como estão (nunca sobrescritos) e valem como ausentes, e cada pessoa liga de novo o vínculo
     (o token novo substitui o ilegível). Desligue a variável quando o ERROR não contar mais nada.
   - Ou esvaziar de propósito só o campo contado, no banco (por exemplo `token` ou `lastfm.sessionkey` com valor `""` nos documentos cujo
     valor começa por `enc:` e não pelo `kid` atual), e subir sem a variável.
4. Depois de recuperar de uma chave perdida (com uma chave nova), apague o documento `data_secrets_migrated` de `global.global`: a marca
   antiga, da chave perdida, é ilegível e nunca é sobrescrita (a passada da subida não roda enquanto ela existir). Sem marca e com valor
   cifrado no banco, texto puro continua sem valer, e a próxima subida grava a marca de novo com a chave nova.

## Arquivos no disco: filas salvas e sessões do player (adendo de 2027-01-02, T-1258)

As filas salvas (`local_database/saved_queues_json/users/<id>.json`) e as sessões do player (`local_database/player_sessions_json/<bot>/<servidor>.json` e
a cópia `.bak`) são dados pessoais. Com `EMPIREMUSE_DATA_KEY`, elas passam a ser cifradas com a mesma cifra e as mesmas chaves, sem variável nova. O código fica em
`utils/sealed_files.py` (ler e gravar) e `utils/seal_pass.py` (a passada da subida).

- **Formato**: o arquivo inteiro é um valor `enc:v1:...`. O AAD, de `associated_data()`, diz o tipo e o dono (`saved_queue` e a pessoa; `session`, o bot e o
  servidor): um arquivo copiado para outro nome não abre. A `.bak` tem o mesmo AAD do JSON.
- **Leitura**: aceita o cifrado e o JSON em texto puro de antes, que passa pelo mesmo esquema. `EMPIREMUSE_DATA_LEGACY_PLAINTEXT` não vale para estes arquivos,
  que não guardam credencial. O que não abre é pulado e fica como está, com um WARNING só com o motivo; um arquivo nunca para os outros.
- **Gravação**: com chave, só bytes cifrados vão ao disco, também no temporário. Uma gravação normal substitui um arquivo que não abre, porque o estado novo é o
  que vale.
- **Sem chave**: funciona em texto puro, com um WARNING por subida; a passada só remove os temporários órfãos. Texto puro nunca substitui um arquivo cifrado: essa gravação é recusada, com WARNING.
- **Tetos**: o texto puro mantém o teto de cada formato; o arquivo cifrado vai até `16 + 4*ceil((teto + 28) / 3)` bytes.
- **Passada da subida**: em segundo plano, numa thread e com pausas, cifra o texto puro e recifra o da chave antiga, também na `.bak`, e remove os temporários
  órfãos só dessas duas pastas. Cada troca é atômica e roda na vez do dono (`pool.user_locks` na fila, `session_lock` na sessão), a mesma das gravações, do apagamento
  de uma pessoa, da exclusão de um servidor e do `hardreset`. Um arquivo apagado nunca volta. O log traz só os totais e os motivos.
- **Apagamento de uma pessoa**: a fila sai pelo nome do arquivo, abra ou não. Uma sessão que não abre ou que o esquema recusa pode ter faixas dela: o passo fica parcial e pendente, o
  arquivo fica, e a próxima subida tenta de novo. Com a chave perdida de vez ou o arquivo corrompido, todo apagamento fica parcial até o arquivo ser regravado por um player daquele servidor ou
  apagado à mão pelo operador.

**Quando a chave antiga pode sair**: `EMPIREMUSE_DATA_KEY_OLD` só pode ser apagada depois de uma subida em que a linha "Filas salvas e sessões no disco" mostre zero
recifrados, zero ilegíveis e zero falhas, além do que a migração dos tokens já pede.

**Voltar a uma versão anterior**: a versão anterior não lê os arquivos cifrados e pode gravar por cima deles, então as filas salvas e as sessões podem se perder de vez.
Antes de voltar, copie `local_database/saved_queues_json/` e `local_database/player_sessions_json/` para fora da pasta do bot; restaure a cópia ao subir de novo a versão nova.

**O que continua em texto puro**: as sessões no MongoDB (`player_sessions_json`), os dados antigos que o bot não lê mais (`local_database/saved_queues_v1/`,
`local_database/player_sessions/` e a coleção `player_sessions`) e, sem chave, estes arquivos também.

| Ameaça | Resposta |
|---|---|
| Cópia do disco ou de um backup | Só arquivos cifrados; a chave fica no ambiente do processo. |
| Chave errada ou ausente na subida | A passada não regrava nem apaga o que não abre, e sem chave uma gravação por cima é recusada. Com a chave certa de volta, abre o que ainda estiver lá. Não volta o que mudou no meio: com a chave errada, uma gravação normal substitui o arquivo; com a errada ou sem chave, um player que termina apaga a sessão daquele servidor, e a pessoa pode apagar os próprios dados. |
| Queda no meio da passada | Troca atômica: fica o arquivo antigo ou o novo; a próxima subida termina e remove o temporário. |
| Arquivo de uma pessoa posto no nome de outra | O AAD falha e o arquivo não abre. |
| Dado apagado que volta pela passada | A passada relê o arquivo na vez do dono e pula o que já saiu. |
| Texto puro plantado no lugar de um cifrado | Aceito, como antes: passa pelo esquema e não traz credencial. Quem escreve no disco do bot fica fora do escopo. |

## Modelo de ameaças

| Ameaça | Resposta |
|---|---|
| Vazamento do banco (dump, acesso de leitura) | Só valores cifrados; a chave fica no ambiente do processo, fora do banco. |
| Vazamento de backup | Igual: o backup do banco não leva a chave. Guarde a chave fora dos backups do banco. |
| Vazamento por log | Nenhum log traz token, valor cifrado ou chave; a chave também é mascarada pelo redator (nome com `KEY`). |
| Vazamento da chave | Troca: nova chave em `EMPIREMUSE_DATA_KEY` e a antiga em `EMPIREMUSE_DATA_KEY_OLD`; a migração recifra tudo e depois a antiga sai. |
| Adulteração ou troca de valores entre pessoas | A tag do GCM e o AAD falham: o valor vale vazio (e é preservado), nunca o de outra pessoa. |
| Chave errada configurada | A subida confere kids e uma amostra e não sobe; nada é sobrescrito. A recuperação explícita (`EMPIREMUSE_DATA_KEY_ALLOW_UNREADABLE=1`) sobe preservando os valores. |
| Token plantado em texto puro | Com `EMPIREMUSE_DATA_LEGACY_PLAINTEXT=off`, texto puro vale vazio e nunca é cifrado, sempre. Com `auto`, o mesmo fora de um banco legado (marca "migrado", marca ilegível, ou sem marca e com cifrado); forjar uma marca nova exige a chave. |
| Marca "migrando" antiga reposta, ou marca apagada sem nada cifrado (modo `auto`) | Risco residual: a subida seguinte volta a confiar no texto puro. Fecha com `EMPIREMUSE_DATA_LEGACY_PLAINTEXT=off` depois da migração. |
| Marca que a chave não lê | WARNING; nunca sobrescrita e a passada não roda, para não deixar legado preso sob a chave errada. |
| Rebaixamento para texto puro | Sem chave, nada é gravado; com qualquer token no banco e sem chave, o bot não sobe. |

Fora do escopo: quem lê a memória ou o ambiente do processo (já tem a chave e o token do bot), e quem tem escrita no banco e apaga valores.

## Alternativas Consideradas

### Alternativa 1: Fernet
- **Prós**: API de alto nível, no mesmo pacote.
- **Contras**: AES-128-CBC com HMAC, sem dado associado (não amarra o valor ao documento) e sem identificador de chave no formato.
- **Por que não**: o pedido é chave de 256 bits, troca com `kid` e AAD.

### Alternativa 2: Hash em vez de cifra (para o token do RPC)
- **Prós**: nem a chave do processo recupera o valor.
- **Contras**: o bot mostra o token do RPC de novo à pessoa e precisa enviar a sessão do Last.fm e o refresh token aos serviços.
- **Por que não**: esses valores precisam voltar a ser texto puro.

### Alternativa 3: Cifra do banco inteiro (Mongo com cifra em repouso, disco cifrado)
- **Prós**: cobre todos os dados.
- **Contras**: não protege um dump lógico nem um backup exportado, e depende do provedor.
- **Por que não**: pode somar, mas não substitui a cifra na aplicação.

## Consequências

### Positivas
- Um banco ou backup vazado não entrega credenciais usáveis.
- Um ponto só (`utils/db.py` com `utils/secret_fields.py`) cobre todo leitor e gravador atual e futuro desses campos; o acesso cru da
  subida e da migração fica em `utils/secret_store.py`, um adaptador por backend.

### Negativas
- Dependência nova (`cryptography`; no macOS Intel fica na 48.0.1, a última versão com wheel lá).
- Perder a chave equivale a desligar todos os vínculos: cada pessoa liga de novo.
- Filtro de banco por valor exato desses campos deixa de funcionar (hoje não há nenhum).

### Riscos e Mitigações
- **Risco**: subir sem a chave depois de ter cifrado.
  - **Mitigação**: o bot não sobe, e o log diz qual variável configurar.
- **Risco**: um valor corrompido trava toda subida.
  - **Mitigação**: o ERROR conta por campo; a recuperação acima (chave certa, `EMPIREMUSE_DATA_KEY_ALLOW_UNREADABLE=1` ou esvaziar o campo).
- **Risco**: a marca de migração não é gravada (falha do banco no fim da passada).
  - **Mitigação**: a passada roda de novo na próxima subida; com a marca "migrando" válida, o legado restante ainda migra.
- **Risco**: a chave antiga fica configurada para sempre.
  - **Mitigação**: o log da migração conta o que foi recifrado; com zero ilegíveis e zero recifrados, apague `EMPIREMUSE_DATA_KEY_OLD`.
