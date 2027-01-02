# Incidente de segurança: o que fazer e quem avisar

Para quem opera a instância hospedada do EmpireMuse. Quem hospeda uma cópia responde pelos próprios dados e pode usar este roteiro como base.
Não é parecer jurídico.

**É incidente** quando alguém sem permissão vê, copia, muda, apaga ou pode ter usado dados ou chaves do bot: token do bot, segredo do login,
banco de dados, chave dos dados, sessões do painel ou arquivos do servidor. Uma suspeita séria já inicia o roteiro.

**Nunca escreva em issue, PR, commit ou canal público:** a falha ainda aberta, segredos ou dados de pessoas.

## 1. Na primeira hora

1. **Anote a hora em que você soube.** Os prazos da seção 3 contam quando se sabe que dados pessoais foram afetados.
2. **Copie os logs antes de reiniciar, se isso levar só alguns minutos.** Recriar um contêiner apaga os logs dele. Ligue também
   `LOG_RETENTION_HOLD=true` ([guia de logs](../guides/logs.md)), que pausa a limpeza automática. Se o dano continua acontecendo, feche a porta primeiro.
3. **Feche a porta.** Troque o que vazou, conforme a tabela. **Se vazou o `.env` ou alguém entrou no servidor, troque tudo.**
4. **Guarde as provas.** Anote versão, horários e o que foi feito. Não apague nem reinstale antes disso.
5. Se não der para conter sem parar o serviço, pare o serviço.

| O que vazou | O que fazer |
| :--- | :--- |
| Token de um bot: `TOKEN`, `TOKEN_RESERVE_*`, `TOKEN_RADIO_*` | Redefinir no Portal do Desenvolvedor do Discord, um por aplicativo, atualizar o `.env` e reiniciar. O antigo para de valer na hora |
| Segredo do login do Discord: `PANEL_OAUTH_CLIENT_SECRET` | Redefinir no Portal e atualizar **só no bot**: o painel não guarda esse segredo |
| Chave entre o painel e o bot: `EXTERNAL_PANEL_API_SECRET` (no painel, `BOT_API_SECRET`) | Trocar nos dois lados e deixar `EXTERNAL_PANEL_API_SECRET_PREVIOUS` **vazia**: com ela preenchida, a chave vazada continua valendo até a data marcada |
| Assinatura das sessões: `EXTERNAL_PANEL_SIGNING_SECRET`, `PANEL_COOKIE_SECRET` | Trocar o segredo e encerrar todas as sessões (linha abaixo) |
| Sessões do painel | Aumentar `PANEL_SESSION_EPOCH` e reiniciar: todos entram de novo. Só reiniciar não basta, e o número nunca pode diminuir ([guia do painel](../guides/painel-web.md)) |
| Banco de dados: `MONGO` | Trocar a senha e conferir quais endereços podem acessar |
| Chave dos dados: `EMPIREMUSE_DATA_KEY` | Seguir a troca de chave do [ADR 0009](../adr/0009-tokens-cifrados-no-banco.md). **Se o banco também vazou, isso não basta** (linha abaixo) |
| Chave dos dados **e** banco | Os acessos copiados continuam funcionando, mesmo com chave nova. Revogar o YouTube na conta Google ([guia, seção 7](../guides/youtube-oauth.md)), apagar os tokens de RPC guardados e avisar as pessoas para remover o aplicativo na conta do Last.fm e vincular de novo |
| `YOUTUBE_OAUTH_REFRESH_TOKEN` | Revogar na conta Google e gerar outro |
| `SPOTIFY_CLIENT_SECRET`, `LASTFM_KEY` e `LASTFM_SECRET` | Trocar na conta de desenvolvedor de cada serviço e atualizar o `.env` |
| `RPC_SERVER_SECRET` e a senha do Lavalink | Trocar nos dois lados (o bot e o serviço) e reiniciar os dois |
| Webhook: `ERROR_REPORT_WEBHOOK`, `AUTO_ERROR_REPORT_WEBHOOK` | Apagar no Discord e criar outro |
| `DOCKERHUB_TOKEN` (segredo do GitHub Actions) | Revogar no Docker Hub, criar outro e conferir se alguma imagem foi publicada sem você |

## 2. Entender o tamanho

Responda por escrito, mesmo que a resposta seja "ainda não sei":

- Quais dados foram afetados e de quantas pessoas? Há crianças ou adolescentes?
- Quando começou, quando terminou e como aconteceu?
- Os dados estavam cifrados? A chave também vazou?
- O que pode acontecer com essas pessoas?

## 3. Quem avisar, e até quando

| Quem | Quando avisar | Prazo |
| :--- | :--- | :--- |
| **Discord** | Acesso ou uso sem permissão de dados vindos da API do Discord, ou incidente que provavelmente comprometa os sistemas que tratam esses dados. Vale mesmo sem risco comprovado para as pessoas | Sem demora: no mesmo dia, com o que já se sabe |
| **ANPD** | Risco ou dano relevante às pessoas | 3 dias úteis. Dá para completar em até 20 dias úteis, contados da comunicação |
| **As pessoas afetadas** | Risco ou dano relevante a elas | 3 dias úteis, uma a uma quando der; senão, no site e no servidor de suporte, por no mínimo 3 meses |
| **Autoridade da União Europeia** | Quando a lei de lá se aplicar | Conferir com um advogado no mesmo dia: o prazo é curto |

A resolução da ANPD conta os prazos em dobro para agentes de pequeno porte. Trabalhe com 3 dias e só use o dobro se um advogado confirmar que
ele vale aqui.

**Como avisar a ANPD:** pelo formulário eletrônico dela, enviado pelo encarregado ou por um representante, junto com o documento que prova esse papel. Depois de
avisar as pessoas, envie à ANPD a declaração de que isso foi feito e por quais meios, em até 3 dias úteis após o fim do prazo do aviso às pessoas.

**Canal do Discord:** ainda **não confirmado**. Os Termos mandam avisar, mas a cópia consultada não diz o endereço. Antes de precisar, quem opera abre
<https://support-dev.discord.com> logado, confirma o canal e escreve aqui. Até lá, use o pedido de ajuda desse site.

### Aviso ao Discord (modelo)

> **Subject:** Security incident notice – application EmpireMuse (application ID: ___)
>
> We are notifying you of a security incident affecting our application, as required by the Developer Terms of Service.
>
> - Application and team: ___ / contact: ___
> - When we became aware (UTC): ___ / when it happened (UTC): ___
> - What happened, as far as we know: ___
> - API Data affected (types, approximate number of users and servers): ___
> - Was the data encrypted, and was the key exposed: ___
> - What we have done (credentials reset, access closed): ___
> - What we will do next, and when we will update you: ___
> - Other notices sent or planned (users, authorities): ___
>
> We will keep you updated and will answer any request for information.

Nunca inclua tokens, senhas nem dados de pessoas no aviso. Diga o que ainda não sabe em vez de supor. Atualize o Discord a cada novidade e no
encerramento.

### Aviso às pessoas (o que precisa constar)

Em linguagem simples: quais dados, o que protegia esses dados, os riscos, o que já foi feito e o que será feito, a data em que soubemos, o
motivo se o aviso atrasou e o contato. Diga também o que a pessoa pode fazer, por exemplo trocar uma senha ou refazer um vínculo.

## 4. Encerrar e registrar

1. Corrija a causa, com um teste que falharia antes da correção, e procure o mesmo erro em outros lugares.
2. Guarde o registro por **no mínimo 5 anos**, contados da data do registro, fora do repositório, **mesmo que ninguém precise ser avisado**: data em que soubemos, o que aconteceu,
   dados e número de pessoas, avaliação do risco, correções, avisos enviados ou o motivo de não avisar.
3. Revise este roteiro com o que faltou.

## Fontes

- [Resolução CD/ANPD nº 15/2024](https://www.legisweb.com.br/legislacao/?id=458235), artigos 6º, 9º e 10, lida em 2027-01-02.
- Termos de Desenvolvedor do Discord, seção 5(c). Foi lida a
  [cópia de outubro de 2022](https://github.com/discord/discord-api-docs/blob/48d3c2d324796d8236355262ace3b22c1d29acb0/docs/policies_and_agreements/Developer_Terms_of_Service.md);
  a [versão atual](https://support-dev.discord.com/hc/en-us/articles/8562894815383-Discord-Developer-Terms-of-Service) precisa ser conferida por uma pessoa.
