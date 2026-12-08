import java.net.HttpURLConnection;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;

/**
 * Clientes Java do teste do filtro de saída (os do Lavalink). Imprime OK, BODY:texto ou BLOCKED.
 * Uso: Client httpclient URL | Client urlconn URL | Client socket HOST PORT
 */
public class Client {
    public static void main(String[] args) {
        String result;
        try {
            result = switch (args[0]) {
                case "httpclient" -> {
                    HttpClient client = HttpClient.newBuilder().followRedirects(HttpClient.Redirect.NORMAL)
                            .connectTimeout(Duration.ofSeconds(2)).build();
                    HttpResponse<String> reply = client.send(HttpRequest.newBuilder(URI.create(args[1]))
                            .timeout(Duration.ofSeconds(4)).build(), HttpResponse.BodyHandlers.ofString());
                    yield "BODY:" + reply.body();
                }
                case "urlconn" -> {
                    HttpURLConnection conn = (HttpURLConnection) URI.create(args[1]).toURL().openConnection();
                    conn.setConnectTimeout(2000);
                    conn.setReadTimeout(4000);
                    yield "BODY:" + new String(conn.getInputStream().readNBytes(16), StandardCharsets.US_ASCII);
                }
                case "socket" -> {
                    try (Socket socket = new Socket()) {
                        socket.connect(new InetSocketAddress(args[1], Integer.parseInt(args[2])), 1500);
                        socket.setSoTimeout(1500);
                        yield new String(socket.getInputStream().readNBytes(2), StandardCharsets.US_ASCII).equals("ok") ? "OK" : "BLOCKED";
                    }
                }
                default -> "BLOCKED";
            };
        } catch (Exception e) {
            result = "BLOCKED";
        }
        System.out.println(result);
    }
}
