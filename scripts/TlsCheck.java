import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import javax.net.ssl.SSLException;

/**
 * Conexão TLS real pelo trust store padrão da JRE (cacerts): o lado Java/Lavalink da imagem. Uso: TlsCheck https://host ...
 *
 * Falha de handshake ou de certificado (SSLException: raiz que falta no cacerts) reprova na hora, sem nova tentativa. Falha de rede
 * (IOException que não é SSL) é aviso, com 3 tentativas; o programa só falha se algum handshake falhar ou se NENHUM host fechar o TLS.
 */
public class TlsCheck {
    private static final int ATTEMPTS = 3;

    public static void main(String[] urls) throws Exception {
        HttpClient client = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(10)).build();
        int verified = 0;
        int trustFailures = 0;
        for (String url : urls) {
            IOException lastNetwork = null;
            boolean ok = false;
            for (int attempt = 0; attempt < ATTEMPTS && !ok; attempt++) {
                try {
                    HttpRequest request = HttpRequest.newBuilder(URI.create(url))
                            .method("HEAD", HttpRequest.BodyPublishers.noBody()).timeout(Duration.ofSeconds(15)).build();
                    int status = client.send(request, HttpResponse.BodyHandlers.discarding()).statusCode();
                    System.out.println("OK " + url + " HTTP " + status);
                    ok = true;
                    verified++;
                } catch (SSLException e) {
                    System.err.println("FALHA DE CONFIANÇA " + url + ": " + e);
                    trustFailures++;
                    break;
                } catch (IOException e) {
                    lastNetwork = e;
                    if (attempt + 1 < ATTEMPTS) {
                        Thread.sleep(2000);
                    }
                }
            }
            if (!ok && lastNetwork != null) {
                System.err.println("AVISO rede " + url + ": " + lastNetwork);
            }
        }
        boolean failed = trustFailures > 0 || verified == 0;
        if (verified == 0 && trustFailures == 0) {
            System.err.println("Nenhum host fechou o TLS (só falhas de rede): nada foi provado.");
        }
        System.exit(failed ? 1 : 0);
    }
}
