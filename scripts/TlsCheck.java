import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;

/** Conexão TLS real pelo trust store padrão da JRE (cacerts): o lado Java/Lavalink da imagem. Uso: TlsCheck https://host ... */
public class TlsCheck {
    public static void main(String[] urls) throws Exception {
        HttpClient client = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(10)).build();
        int failed = 0;
        for (String url : urls) {
            Exception last = null;
            boolean ok = false;
            for (int attempt = 0; attempt < 3 && !ok; attempt++) {
                try {
                    HttpRequest request = HttpRequest.newBuilder(URI.create(url))
                            .method("HEAD", HttpRequest.BodyPublishers.noBody()).timeout(Duration.ofSeconds(15)).build();
                    int status = client.send(request, HttpResponse.BodyHandlers.discarding()).statusCode();
                    System.out.println("OK " + url + " HTTP " + status);
                    ok = true;
                } catch (Exception e) {
                    last = e;
                    Thread.sleep(2000);
                }
            }
            if (!ok) {
                System.err.println("FALHOU " + url + ": " + last);
                failed++;
            }
        }
        System.exit(failed == 0 ? 0 : 1);
    }
}
