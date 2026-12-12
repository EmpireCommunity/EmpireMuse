# ADR-0008: Filtro de saída para o bot em container (nftables por MAC, com trava)

**Data**: 2026-12-12
**Status**: Aceito (só o repositório e a prova em CI; instalar num host é opcional e decisão de quem o opera)
**Decisores**: MAESTRO, Equipe de Arquitetura e Engenharia EmpireMuse

## Contexto

A [ADR-0007](0007-filtro-de-saida-nftables.md) filtra a saída do bot que roda direto no host, pelo uid e no hook `output`. Em container esse desenho não serve: o tráfego do bot chega ao host encaminhado, sem uid, e se divide em três caminhos. Para outra rede e para a internet ele passa pelo hook `forward`; para o próprio host, pelo `input`; e para um vizinho da mesma rede do Docker ele nem sai da ponte, onde só a família `bridge` o vê. Além disso o container é recriado a cada `/update`, e o auxiliar que faz isso só lê o `docker-compose.yml`.

O risco maior não é a regra errada, é a ausência silenciosa: um bot que sobe sem o filtro, ou com uma rede que o filtro não reconhece, funciona normalmente e ninguém percebe.

## Decisão

1. **Duas tabelas próprias**, `inet` (`forward` e `input`) e `bridge` (`forward`), carregadas numa transação só. As regras do Docker não são tocadas, e as nossas não dependem do backend dele.
2. **Um MAC fixo por rede do bot** como identidade, declarado num bloco opt-in comentado em cada compose. O updater não muda.
3. **Uma trava**: um arquivo em `/run` com os MACs aprovados, lidos das tabelas em uso, que só existe com o filtro validado no modo que recusa. O container a monta sem permitir que o Docker crie o caminho; sem ela, não inicia.
4. **A checagem de subida fica na imagem** (`empiremuse/egress_lock.py`, no começo do `main`): com a trava montada, toda interface ativa tem de estar nela.
5. **Falha fechada, sem religar sozinho**: retirar a trava implica parar o bot, e só depois as tabelas saem. Um vigia confere tabelas e container a cada minuto. A volta é um comando único e documentado, que valida antes de iniciar.
6. A unit roda antes do `docker.service` e só fala com o Docker se ele já estiver ativo, para o boot nunca travar.

Instalação, recuperação, exceções e limites: `deploy/egress-filter/COMPOSE.md`.

## Alternativas Consideradas

### Alternativa 1: IP fixo do container como identidade
- **Prós**: aparece em qualquer ferramenta; não exige Engine recente.
- **Contras**: exige escolher sub-redes, precisa de um endereço para IPv4 e outro para IPv6 e não é estável numa rede externa compartilhada.
- **Por que não**: o MAC cobre os dois protocolos com um valor e não mexe no endereçamento de quem já tem a rede criada.

### Alternativa 2: nome da ponte do Docker
- **Prós**: regra curta, sem mudar o container.
- **Contras**: vale para todos os containers da rede.
- **Por que não**: não separa o bot dos vizinhos dele na rede do proxy reverso, nem filtra o que acontece dentro dela.

### Alternativa 3: regra dentro do namespace de rede do container
- **Prós**: dá para usar o uid, como no modo host.
- **Contras**: some a cada recriação e precisa de um processo privilegiado que a reponha a tempo.
- **Por que não**: abre uma janela sem filtro em toda atualização.

### Alternativa 4: arquivo de override (`docker-compose.egress.yml`)
- **Prós**: o compose principal fica intacto; liga e desliga com um `-f`.
- **Contras**: o auxiliar do `/update` e os gerenciadores de arquivo único só leem o principal; um override único também não serve a todas as variantes de rede.
- **Por que não**: a primeira atualização recriaria o bot sem o filtro. Ensinar o auxiliar a ler overrides ampliaria o código que roda com mais privilégio.

### Alternativa 5: Lavalink em container e rede próprios
- **Prós**: o filtro poderia ser mais estrito só para ele.
- **Contras**: separa o que hoje se fala por loopback e muda o ciclo de vida do processo.
- **Por que não agora**: o bot também não precisa de destino interno, então o mesmo filtro serve aos dois.

## Consequências

### Positivas
- Cobre vizinhos, outras redes, host e rede local, em IPv4 e IPv6, com o mesmo conjunto de faixas do modo host.
- Sobrevive ao `/update`, ao reinício do daemon e ao reboot sem mudar o updater.
- Quem não ativa não é afetado.

### Negativas
- Exige Engine 25.0.3 e Compose 2.24.0, e só funciona com redes `bridge` num Linux com systemd.
- Um vizinho da mesma ponte vê timeout em vez de recusa imediata.
- Uma rede nova pede um MAC novo nos dois lados (compose e variáveis do filtro).

### Riscos e Mitigações
- **Risco**: o bot fica parado depois de uma falha do filtro.
  - **Mitigação**: é a escolha (falha fechada); o alerta registra a causa e o comando de recuperação.
- **Risco**: alguém troca o compose e perde o bloco.
  - **Mitigação**: o vigia para o bot em até um minuto.
- **Risco**: mudança de comportamento do Docker.
  - **Mitigação**: a prova roda com Docker de verdade no CI, nos dois backends de firewall.
