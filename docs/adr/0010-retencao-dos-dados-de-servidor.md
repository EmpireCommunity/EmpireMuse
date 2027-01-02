# ADR-0010: Retenção dos dados de um servidor sem bots

**Data**: 2027-01-02
**Status**: Aceito
**Decisores**: Dono do projeto (prazo de 90 dias, 2026-11-08), Equipe de Engenharia EmpireMuse

## Contexto

Quando o último bot sai de um servidor, a configuração, as playlists, as rádios e as sessões dele ficam no banco para sempre. Apagar cedo
demais, ou por engano (uma queda lida como saída), não tem volta.

## Decisão

- **Prazo**: 90 dias (`GUILD_DATA_RETENTION_DAYS`, de 30 a 365), contados da primeira vez que o bot vê a ausência, nunca de uma data no passado.
- **Pool**: a marca (`global.guild_departures`) guarda a data e os ids dos bots. A contagem segue enquanto um desses bots ainda está no pool e
  recomeça só quando nenhum está: trocar um bot não zera o prazo de todos, e outra instância no mesmo banco, sem nenhum bot em comum, não herda
  a contagem. Uma instância que divide um bot com esta herda, e não conhece os outros bots: só uma por banco pode ter `GUILD_DATA_ERASE=true`.
- **Prova**: só conta como ausência a resposta certa de todos os bots prontos (`pool_in_guild`). Logo antes de apagar, cada bot pergunta ao
  Discord, e só "não existe" ou "sem acesso" de todos vale; qualquer outra resposta mantém o servidor.
- **Apagamento**: desligado por padrão (`GUILD_DATA_ERASE=false` só conta). Ligado, é por id exato, no máximo 20 servidores por volta, e nada
  sai se os vencidos passam de 20 e da metade dos servidores com dados. Uma falha mantém a marca, e a volta seguinte retoma.
- **O que fica**: banimentos de servidor, o bloqueio de capas de um servidor e o primeiro servidor de uma capa bloqueada (moderação: apagar os
  dados não encerra uma sanção), o `premium` (registro de apoio), o registro de uso e os logs (prazo próprio, mais curto).

## Consequências

- Cada coleção nova do banco global entra em `STORES` ou em `NOT_ERASED` (`utils/guild_retention.py`); a que não entra sai num aviso a cada volta.
- Um bot que não sobe para a retenção inteira; depois de 24 h sai um aviso.
- A volta não alcança dados de bots fora da configuração nem de formatos antigos: a limpeza à mão está em `docs/development.md`.
