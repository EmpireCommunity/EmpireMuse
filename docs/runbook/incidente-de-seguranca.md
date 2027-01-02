# Incidente de segurança: o que fazer e quem avisar

Para quem opera a instância hospedada do EmpireMuse. Quem hospeda uma cópia responde pelos próprios dados e pode usar este roteiro como base.
Não é parecer jurídico.

**É incidente** quando alguém sem permissão vê, copia, muda, apaga ou pode ter usado dados ou chaves do bot: token do bot, segredo do login,
banco de dados, chave dos dados, sessões do painel ou arquivos do servidor. Uma suspeita séria já inicia o roteiro.

**Nunca escreva em issue, PR, commit ou canal público:** a falha ainda aberta, segredos ou dados de pessoas.

## 1. Na primeira hora

1. **Anote a hora em que você soube.** Os prazos da seção 3 contam quando se sabe que dados pessoais foram afetados.
2. **Feche a porta.** Troque primeiro o que vazou:

   | O que vazou | O que fazer |
   | :--- | :--- |
   | Token do bot | Redefinir no Portal do Desenvolvedor do Discord, atualizar a configuração e reiniciar. O token antigo para de valer na hora |
   | Segredo do login (OAuth2) | Redefinir no Portal e atualizar o painel e o bot |
   | Webhook | Apagar e criar outro |
   | Senha do banco | Trocar a senha e conferir quais endereços podem acessar |
   | Chave dos dados (`EMPIREMUSE_DATA_KEY`) | Seguir a troca de chave do [ADR 0009](../adr/0009-tokens-cifrados-no-banco.md). Se o banco também vazou, trate como expostos os acessos do Last.fm, do RPC e do YouTube |
   | Sessões do painel | Encerrar todas: as pessoas entram de novo |

3. **Guarde as provas antes de limpar.** Copie os logs e anote versão, horários e o que foi feito. Não apague nem reinstale antes disso.
4. Se não der para conter sem parar o serviço, pare o serviço.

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
| **ANPD** | Risco ou dano relevante às pessoas | 3 dias úteis. Dá para completar em até 20 dias úteis |
| **As pessoas afetadas** | Risco ou dano relevante a elas | 3 dias úteis, uma a uma quando der; senão, no site e no servidor de suporte |
| **Autoridade da União Europeia** | Quando a lei de lá se aplicar | Conferir com um advogado no mesmo dia: o prazo é curto |

A resolução da ANPD conta os prazos em dobro para agentes de pequeno porte. Trabalhe com 3 dias e só use o dobro se um advogado confirmar que
ele vale aqui.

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
2. Guarde o registro por **no mínimo 5 anos**, fora do repositório, **mesmo que ninguém precise ser avisado**: data em que soubemos, o que aconteceu,
   dados e número de pessoas, avaliação do risco, correções, avisos enviados ou o motivo de não avisar.
3. Revise este roteiro com o que faltou.

## Fontes

- [Resolução CD/ANPD nº 15/2024](https://www.legisweb.com.br/legislacao/?id=458235), artigos 6º, 9º e 10, lida em 2027-01-02.
- Termos de Desenvolvedor do Discord, seção 5(c). Foi lida a
  [cópia de outubro de 2022](https://github.com/discord/discord-api-docs/blob/48d3c2d324796d8236355262ace3b22c1d29acb0/docs/policies_and_agreements/Developer_Terms_of_Service.md);
  a [versão atual](https://support-dev.discord.com/hc/en-us/articles/8562894815383-Discord-Developer-Terms-of-Service) precisa ser conferida por uma pessoa.
