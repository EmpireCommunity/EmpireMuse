# ADR-0007: Filtro de saída no kernel (nftables por uid) para o bot e o Lavalink

**Data**: 2026-12-02
**Status**: Aceito (fase 1: só o repositório e a prova em CI; a instalação no host depende do OK explícito do dono)
**Decisores**: MAESTRO, Equipe de Arquitetura e Engenharia EmpireMuse

## Contexto

O Lavalink busca, de dentro da máquina do bot, os links que os usuários pedem. A checagem do bot antes do pedido (resolve o host e recusa endereço não público) não cobre o que acontece depois: um redirecionamento do servidor remoto e uma nova resolução de DNS pelo Lavalink escapam dela (resíduo descrito no CHANGELOG da correção anterior). Uma barreira de rede independente do cliente resolve as duas coisas no mesmo ponto, o IP de destino na hora de conectar.

Medido em um Lavalink de teste isolado (rede sem rota de saída e um proxy que só conta): com `httpConfig` e também com `-Dhttp(s).proxyHost`, **só a fonte `http` passa pelo proxy**; o plugin do YouTube, o SoundCloud, o Vimeo, o Bandcamp e o Twitch resolvem DNS direto. Um proxy cooperativo, portanto, não cobre todos os clientes.

## Decisão

Um filtro nftables no hook `output`, em tabela própria (`inet empiremuse_egress`), com **despacho positivo por `meta skuid`** do bot (o Lavalink é processo filho dele no host-run): só os pacotes do bot entram numa cadeia `bot_out`; pacotes de outros uids e os pacotes sem dono gerados pelo kernel (NDP, MLD, IGMP) seguem a policy `accept` e nunca são tocados. Em `bot_out`: respostas a conexões que chegam passam por `ct state`; exceções exatas `127.0.0.1:porta` (Lavalink, web do bot, relay das rádios) e DNS em `127.0.0.53:53`; depois negação de todo endereço local do host (`fib daddr type local`) e das faixas internas, IPv4 e IPv6, para TCP e UDP. Recusa imediata (`reject`) em vez de `drop`. Modo observação (só conta e registra) antes de enforçar, verificação estrutural em mundo fechado (fail-closed) no início do bot, na instalação e no reload, e um vigia que a cada minuto exige a tabela viva igual a um retrato aprovado e aprovada de novo na validação em modo que recusa, e age depois de 2 falhas consecutivas (1 a 2 minutos: a primeira execução em até 60 s e a segunda 60 s depois). O vigia exige o modo que recusa: para voltar ao modo observação é preciso desligar antes o timer do vigia. A prova roda no CI, em namespaces de rede descartáveis, com o mesmo arquivo de regras de produção e clientes Python e Java.

Detalhes operacionais, inventário de portas e instalação: `deploy/egress-filter/README.md`.

## Alternativas Consideradas

### Alternativa 1: proxy de saída (Squid) apontado por `httpConfig`
- **Prós**: filtra por nome e por conteúdo; padrão conhecido.
- **Contras**: cooperativo (só filtra quem o usa, e a medição acima mostra que a maioria dos clientes do Lavalink não usa); um daemon a mais (RAM justa) e um ponto de falha que para a música.
- **Por que não**: não fecha o risco para todos os clientes.

### Alternativa 2: regra por cgroup (`socket cgroupv2`)
- **Prós**: não depende de uid.
- **Contras**: o Lavalink é filho do bot no mesmo cgroup; separá-lo exige mudar como ele é iniciado.
- **Por que não**: o `skuid` já separa o bot dos demais processos do host; separar o Lavalink do bot fica no backlog (uid próprio).

### Alternativa 3: `IPAddressDeny=` do systemd na unit do bot
- **Prós**: sem regra de firewall à parte.
- **Contras**: filtra só por IP, sem porta: não permite `127.0.0.1:8090` e negar o resto do loopback.
- **Por que não**: o loopback é o alvo mais relevante e precisa da granularidade IP:porta.

### Alternativa 4: Lavalink sob uid próprio
- **Prós**: separação mais forte; o filtro poderia ser mais estrito só para o Lavalink.
- **Contras**: muda o ciclo de vida do processo (hoje o bot o inicia).
- **Por que não agora**: backlog; o filtro por uid do bot já fecha o risco medido.

## Consequências

- Positivas: decide por IP na conexão para qualquer cliente; cobre redirecionamento e re-resolução de DNS; sem daemon novo; rollback é apagar uma tabela.
- Negativas: filtra por IP e porta, não por nome; vale para o bot inteiro (que não precisa de destino interno além do listado); só o host-run (o modo compose usa ganchos diferentes: [ADR-0008](0008-filtro-de-saida-compose.md)); a rádio ao vivo exige a porta fixa do relay (`RADIO_RELAY_PORT`) e o filtro acompanhando.
- Riscos operacionais: falha aberta se a tabela sumir (mitigada pela dependência na unit, pelo check no início do bot e pelo vigia, que age em 1 a 2 minutos); porta legítima esquecida (mitigada pela observação antes de enforçar).
